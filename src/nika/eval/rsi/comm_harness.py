"""Real NikaScheduler multi-sender communication harness for peer_comm RSI."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from nextloop import (
    EventStore,
    EventType,
    ModelProvider,
    SQLiteEventStore,
    ToolCall,
    ToolCallTrace,
    project_traces,
)

from nika.contracts import (
    ALL_DECLARED_TOOLS,
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    SessionIdentity,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.core.tool_provenance import ProvenanceEventStore
from nika.core.tools import NikaToolRuntime
from nika.im.feishu import RecordedFeishuTransport
from nika.runtime.delivery import SchedulerDeps
from nika.runtime.message_context import sender_kind
from nika.runtime.scheduler import NikaScheduler
from nika.runtime.sessions import iter_surface_messages
from nika.skills.packs import load_specialist_packs
from nika.storage.db import ChildTaskSpec, NikaLedger, TaskRecord

from ..fixtures import LocalPocketContractServer
from .live_scheduler import _parse_json_args, _register_live_tools
from .schema import ExecutionArtifacts, RsiCase


async def _blank_envelope(*_args: Any, **_kwargs: Any) -> str:
    return ""


async def _legacy_fifo_specialist(
    self: NikaLedger, session_id: str
) -> TaskRecord | None:
    row = await self._query_one_task(
        "SELECT * FROM tasks WHERE session_id = ? AND kind != 'consult' LIMIT 1",
        (session_id,),
    )
    if row is None:
        return None
    return await self._query_one_task(
        "SELECT * FROM tasks WHERE specialist = ? AND kind != 'consult' "
        "AND status = 'queued' AND NOT EXISTS ("
        "  SELECT 1 FROM tasks r WHERE r.specialist = tasks.specialist "
        "  AND r.kind != 'consult' AND r.status = 'running'"
        ") ORDER BY created_at ASC, rowid ASC LIMIT 1",
        (str(row.specialist),),
    )


def _legacy_parse_peer(args: Mapping[str, Any]) -> Any:
    from nika.contracts import PeerMessageRequest
    from nika.contracts import SpecialistId as Sid

    raw_files = args.get("files") or ()
    files = (
        tuple(str(i) for i in raw_files)
        if isinstance(raw_files, (list, tuple))
        else ()
    )
    return PeerMessageRequest(
        specialist=Sid(str(args["specialist"])),
        message=str(args.get("message") or "continue"),
        files=files,
        constraints=str(args.get("constraints") or ""),
        acceptance=str(args.get("acceptance") or ""),
        wait=True,
        cancel_task_id="",
    )


def _strip_envelope_if_disabled() -> None:
    if os.environ.get("NIKA_BENCH_ENVELOPE", "on") == "off":
        import nika.runtime.scheduler as sched_mod

        setattr(sched_mod, "build_turn_envelope", _blank_envelope)  # noqa: B010
    if os.environ.get("NIKA_BENCH_LEGACY", "0") == "1":
        import nika.runtime.scheduler as sched_mod
        import nika.runtime.team_ops as team_mod

        setattr(  # noqa: B010
            NikaLedger,
            "get_next_queued_session_task",
            _legacy_fifo_specialist,
        )
        setattr(  # noqa: B010
            sched_mod, "_parse_peer_message_request", _legacy_parse_peer
        )
        setattr(  # noqa: B010
            team_mod, "_extract_user_interventions", lambda *_a: []
        )


def _turn_start_index(
    surfaces: Mapping[str, Sequence[Any]],
) -> dict[tuple[str, str], int]:
    starts: dict[tuple[str, str], int] = {}
    for sid, events in surfaces.items():
        last_input_id = ""
        for ev in events:
            if ev.event_type == EventType.INPUT_ACCEPTED:
                last_input_id = str(ev.payload.get("input_id") or "")
                continue
            if ev.event_type != EventType.TURN_START:
                continue
            iid = str(ev.payload.get("input_id") or "") or last_input_id
            if iid:
                starts[(sid, iid)] = ev.turn
    return starts


def _task_turn(
    task: TaskRecord,
    starts: Mapping[tuple[str, str], int],
    fallback: dict[str, int],
) -> int:
    iid = task.origin_call_id or task.origin_event_id or task.task_id
    turn = starts.get((task.session_id, iid))
    if turn is None:
        if task.status == TaskStatus.FAILED:
            return -1
        turn = fallback.get(task.session_id, 0) + 1
    fallback[task.session_id] = max(fallback.get(task.session_id, 0), turn)
    return turn


def _turn_number_by_task(
    tasks: Sequence[TaskRecord],
    surfaces: Mapping[str, Sequence[Any]],
) -> dict[str, int]:
    starts = _turn_start_index(surfaces)
    fallback: dict[str, int] = {}
    return {
        task.task_id: _task_turn(task, starts, fallback)
        for task in sorted(tasks, key=lambda t: (t.created_at, t.task_id))
    }


def _extract_turn_record(
    task: TaskRecord,
    events: Sequence[Any],
    turn_no: int,
    settled_mono: float = -1.0,
) -> dict[str, Any]:
    tools: list[str] = []
    tool_args: list[str] = []
    files_written: list[str] = []
    report_calls: list[dict[str, str]] = []
    peer_calls: list[dict[str, Any]] = []
    for tr in project_traces(events):
        if not isinstance(tr, ToolCallTrace) or tr.turn != turn_no:
            continue
        tools.append(str(tr.name))
        tool_args.append(f"{tr.name}({str(tr.arguments)[:160]})")
        args = _parse_json_args(str(tr.arguments))
        if tr.name in ("write", "edit") and args.get("path"):
            files_written.append(str(args["path"]))
        if tr.name == "report_task":
            report_calls.append(
                {
                    "status": str(args.get("status", "")),
                    "summary": str(args.get("summary", "")),
                    "target": str(args.get("target", "")),
                }
            )
        if tr.name == "message_peer":
            peer_calls.append(args)
    assistant_texts = [
        content
        for turn, _ts, role, content in iter_surface_messages(events)
        if turn == turn_no and role == "assistant"
    ]
    reply = task.summary or "\n".join(t for t in assistant_texts if t.strip())
    return {
        "task_id": task.task_id,
        "turn": turn_no,
        "thread_key": task.thread_key,
        "specialist": str(task.specialist),
        "sender": sender_kind(task).value,
        "status": task.status.value,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "settled_mono": settled_mono,
        "prompt": task.prompt,
        "reply": reply,
        "assistant_text": "\n".join(t for t in assistant_texts if t.strip()),
        "report_calls": report_calls,
        "peer_calls": peer_calls,
        "tools": tools,
        "tool_args": tool_args,
        "files_written": files_written,
    }


async def _ensure_main_caller(
    ledger: NikaLedger, runtime: NikaToolRuntime, thread_key: str
) -> tuple[TaskRecord, Any]:
    existing = await ledger.get_latest_card_agent(thread_key, "main")
    if existing is None:
        existing = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id=f"ev_main_{thread_key}",
                origin_call_id=None,
                thread_key=thread_key,
                kind=TaskKind.INGRESS,
                specialist="main",
                depth=0,
                prompt="synthetic bench caller",
            )
        )
        await ledger.mark_task_running(existing.task_id)
    ident = SessionIdentity(
        session_id=existing.session_id,
        task_id=existing.task_id,
        specialist=SpecialistId.MAIN,
        kind=TaskKind.INGRESS,
        depth=0,
    )
    return existing, runtime.scope(ident, frozenset({"message_peer"}))


async def _wait_specialist_busy(
    ledger: NikaLedger, specialist: str, thread_key: str
) -> None:
    for _ in range(600):
        queue = await ledger.list_specialist_queue(specialist, limit=6)
        if any(
            t.thread_key == thread_key and t.status == TaskStatus.RUNNING
            for t in queue
        ):
            return
        await asyncio.sleep(0.1)


async def _call_synthetic_agent(
    action: Mapping[str, Any],
    ledger: NikaLedger,
    runtime: NikaToolRuntime,
) -> Any:
    aid = str(action["id"])
    thread_key = str(action["thread_key"])
    spec = str(action["specialist"])
    main_task, scoped = await _ensure_main_caller(ledger, runtime, thread_key)
    payload: dict[str, Any] = {
        "specialist": spec,
        "message": str(action["message"]),
        "files": list(action.get("files") or ()),
        "constraints": str(action.get("constraints") or ""),
        "acceptance": str(action.get("acceptance") or ""),
    }
    if str(action.get("wait", "settled")) != "settled":
        payload["wait"] = False
    else:
        payload["wait"] = True
    try:
        return await scoped.execute(
            ToolCall(f"call_{aid}", "message_peer", json.dumps(payload)),
            payload,
            session_id=main_task.session_id,
            turn=1,
            step=int(action.get("step", 1)),
            cancel=asyncio.Event(),
        )
    finally:
        latest = await ledger.get_task(main_task.task_id)
        if latest is not None and latest.status == TaskStatus.RUNNING:
            await ledger.settle_delivered(
                main_task.task_id, f"fm_{main_task.task_id}", "ok"
            )


async def _launch_synthetic_agent(
    action: Mapping[str, Any],
    ledger: NikaLedger,
    runtime: NikaToolRuntime,
) -> asyncio.Task[Any]:
    thread_key = str(action["thread_key"])
    spec = str(action["specialist"])
    task = asyncio.create_task(_call_synthetic_agent(action, ledger, runtime))
    expected_call = f"message_1_{action.get('step', 1)}"
    for _ in range(600):
        child = await ledger.get_latest_card_agent(thread_key, spec)
        if child is not None and child.origin_call_id == expected_call:
            break
        if task.done():
            break
        await asyncio.sleep(0.05)
    return task


async def _launch_action(
    action: Mapping[str, Any],
    sched: NikaScheduler,
    ledger: NikaLedger,
    runtime: NikaToolRuntime,
) -> asyncio.Task[Any] | None:
    aid = str(action["id"])
    thread_key = str(action["thread_key"])
    spec = str(action["specialist"])
    await ledger.ensure_thread(thread_key=thread_key, source="web")
    if str(action["sender"]) in ("user", "boss_to_main"):
        requested = (
            "main" if str(action["sender"]) == "boss_to_main" else spec
        )
        await sched.ingest(
            IngressEnvelope(
                event_id=f"ev_{aid}",
                source="web",
                thread_key=thread_key,
                prompt=str(action["message"]),
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                requested_specialist=requested,
            )
        )
        return None
    return await _launch_synthetic_agent(action, ledger, runtime)


@dataclass
class _SettledTracker:
    ledger: NikaLedger
    t0: float
    marks: dict[str, float] = field(default_factory=dict)
    _stop: asyncio.Event = field(default_factory=asyncio.Event)

    async def run(self) -> None:
        while not self._stop.is_set():
            await self.poll()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=0.2)
        await self.poll()

    async def poll(self) -> None:
        now = round(time.monotonic() - self.t0, 3)
        for task in await self.ledger.list_settled_tasks():
            self.marks.setdefault(task.task_id, now)

    def stop(self) -> None:
        self._stop.set()


async def _collect_comm_artifacts(
    ledger: NikaLedger,
    store: EventStore,
    setup_meta: Mapping[str, str],
    *,
    marks: Mapping[str, float] | None = None,
    wall_seconds: float = 0.0,
) -> ExecutionArtifacts:
    settled = await ledger.list_settled_tasks()
    unfinished = await ledger.list_unfinished_tasks()
    known_ids = {t.task_id for t in (*settled, *unfinished)}
    waiting = [
        t
        for t in await ledger.list_waiting_approval_tasks()
        if t.task_id not in known_ids
    ]
    all_tasks = [*settled, *unfinished, *waiting]
    non_consult = [
        t
        for t in all_tasks
        if t.kind != TaskKind.CONSULT and t.prompt != "synthetic bench caller"
    ]
    non_consult.sort(key=lambda t: (t.created_at, t.task_id))
    surfaces: dict[str, Sequence[Any]] = {}
    full_logs: dict[str, Sequence[Any]] = {}
    for sid in {t.session_id for t in non_consult}:
        surfaces[sid] = await store.load_surface(sid)
        full_logs[sid] = await store.load_recovery(sid)
    turn_map = _turn_number_by_task(non_consult, full_logs)
    all_records: list[dict[str, Any]] = []
    for task in non_consult:
        all_records.append(
            _extract_turn_record(
                task, surfaces[task.session_id], turn_map[task.task_id]
            )
        )
    settled_marks = marks or {}
    for rec in all_records:
        rec["settled_mono"] = settled_marks.get(rec["task_id"], -1.0)
    records = [
        r for r in all_records if r["specialist"] != SpecialistId.MAIN.value
    ]
    include_main = setup_meta.get("hard_mode") == "1"
    shown = all_records if include_main else records
    turns_out = [
        {
            "turn": idx,
            "user": (
                f"[{r['specialist']} | {r['sender']} @ {r['thread_key']}] "
                f"{r['prompt']}"
            ),
            "assistant": [r["reply"]],
            "status": r["status"],
            "error": "",
        }
        for idx, r in enumerate(shown, 1)
    ]
    trace = [
        f"[{r['specialist']}#{idx}|{r['thread_key']}|{r['sender']}] "
        f"tools={r['tools']} wrote={r['files_written']} "
        f"reports={len(r['report_calls'])} peers={len(r['peer_calls'])}"
        for idx, r in enumerate(shown, 1)
    ]
    reports = [rc for r in all_records for rc in r["report_calls"]]
    merged = dict(setup_meta)
    merged["wall_seconds"] = f"{wall_seconds:.3f}"
    merged["settled_mono_json"] = json.dumps(dict(settled_marks))
    merged["comm_turns_json"] = json.dumps(records, ensure_ascii=False)
    merged["comm_all_turns_json"] = json.dumps(all_records, ensure_ascii=False)
    return ExecutionArtifacts(
        turns=tuple(turns_out),
        flat_replies=tuple(r["reply"] for r in shown),
        tool_trace=tuple(trace),
        reports=tuple(reports),
        dispatch_calls=(),
        consult_calls=(),
        setup_meta=merged,
    )


async def _drain_all(
    sched: NikaScheduler,
    ledger: NikaLedger,
    pending: list[asyncio.Task[Any]],
    budget_seconds: float,
) -> None:
    if pending:
        await asyncio.wait_for(
            asyncio.gather(*pending, return_exceptions=True),
            timeout=budget_seconds,
        )
    for _ in range(10):
        await asyncio.wait_for(sched.drain(), timeout=budget_seconds)
        open_tasks = await ledger.list_unfinished_tasks()
        if not [t for t in open_tasks if t.kind != TaskKind.CONSULT]:
            return
        await asyncio.sleep(0.1)


async def _wait_child_running(ledger: NikaLedger, thread_key: str) -> None:
    for _ in range(600):
        open_tasks = await ledger.list_open_card_tasks(thread_key)
        if any(
            t.specialist != SpecialistId.MAIN and t.status == TaskStatus.RUNNING
            for t in open_tasks
        ):
            return
        await asyncio.sleep(0.1)


async def _run_comm_script(
    script: Sequence[Mapping[str, Any]],
    sched: NikaScheduler,
    ledger: NikaLedger,
    runtime: NikaToolRuntime,
    repo_ws: Path,
    pending: list[asyncio.Task[Any]],
    turn_timeout: float,
) -> None:
    for idx, raw_action in enumerate(script, 1):
        action = {**raw_action, "step": idx}
        tk = str(action["thread_key"])
        await ledger.set_thread_workspace(tk, str(repo_ws))
        handle = await _launch_action(action, sched, ledger, runtime)
        if handle is not None:
            pending.append(handle)
        wait_mode = str(action.get("wait", "settled"))
        if wait_mode == "running":
            await _wait_specialist_busy(ledger, str(action["specialist"]), tk)
        elif wait_mode == "child_running":
            await _wait_child_running(ledger, tk)
        elif wait_mode == "drain":
            await _drain_all(sched, ledger, pending, turn_timeout)
        elif wait_mode == "settled":
            if handle is not None:
                await asyncio.wait_for(handle, timeout=turn_timeout)
            await asyncio.wait_for(sched.drain(), timeout=turn_timeout)
    await _drain_all(sched, ledger, pending, turn_timeout)


async def execute_comm_case(
    case: RsiCase,
    provider: ModelProvider,
    repo_root: Path,
    ws: Path,
    base_td: Path,
    setup_meta: Mapping[str, str],
    *,
    turn_timeout: float = 420.0,
) -> ExecutionArtifacts:
    """Run scripted multi-sender actions through the real NikaScheduler."""
    _strip_envelope_if_disabled()
    script = json.loads(setup_meta.get("comm_script_json", "[]"))
    db_path = base_td / "comm_nika.db"
    ledger = NikaLedger(db_path)
    raw_store = SQLiteEventStore(str(db_path))
    store = ProvenanceEventStore(raw_store)
    srv = LocalPocketContractServer(agent_token="pkt_tok")
    pending: list[asyncio.Task[Any]] = []
    subdir = setup_meta.get("workspace_subdir", "").strip()
    repo_ws = (ws / subdir).resolve() if subdir else ws
    extra_roots = (repo_ws,) if subdir else ()
    t0 = time.monotonic()
    tracker = _SettledTracker(ledger, t0)
    tracker_task = asyncio.create_task(tracker.run())
    timed_out = ""
    try:
        async with httpx.AsyncClient(
            transport=srv.asgi_transport(), base_url="http://pocket.local"
        ) as client:
            runtime = _register_live_tools(
                ws, base_td, store, ledger, client, extra_roots=extra_roots
            )
            packs = load_specialist_packs(
                repo_root / "specialists",
                available_tools=ALL_DECLARED_TOOLS,
                shared_skills_dir=repo_root / "skills",
            )
            mem_dir = base_td / "memory"
            mem_dir.mkdir(parents=True, exist_ok=True)
            sched = NikaScheduler(
                SchedulerDeps(
                    ledger=ledger,
                    store=store,
                    provider=provider,
                    runtime=runtime,
                    packs=packs,
                    feishu_transport=RecordedFeishuTransport(),
                    memory_dir=mem_dir,
                )
            )
            try:
                await _run_comm_script(
                    script,
                    sched,
                    ledger,
                    runtime,
                    repo_ws,
                    pending,
                    turn_timeout,
                )
            except TimeoutError:
                timed_out = f"exceeded {turn_timeout:.0f}s"
                for h in pending:
                    h.cancel()
            finally:
                await sched.close()
            await tracker.poll()
            meta = {**setup_meta, "timed_out": timed_out}
            return await _collect_comm_artifacts(
                ledger,
                store,
                meta,
                marks=tracker.marks,
                wall_seconds=time.monotonic() - t0,
            )
    finally:
        tracker.stop()
        await tracker_task
        raw_store.close()
        await ledger.close()
