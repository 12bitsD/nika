"""Real NikaScheduler multi-agent E2E runner for main_collab live cases."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
from nextloop import (
    EventStore,
    EventType,
    ModelProvider,
    NewEvent,
    SQLiteEventStore,
    ToolCallTrace,
    project_traces,
)

from nika.contracts import (
    ALL_DECLARED_TOOLS,
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.core.tool_provenance import ProvenanceEventStore
from nika.core.tools import NikaToolRuntime
from nika.im.feishu import RecordedFeishuTransport
from nika.im.feishu_doc import register_feishu_doc_tools
from nika.im.pocket import PocketRpcClient, register_pocket_tools
from nika.memory.wiki import WikiMount, register_wiki_tools
from nika.runtime.delivery import SchedulerDeps
from nika.runtime.scheduler import NikaScheduler
from nika.runtime.sessions import register_session_tools
from nika.runtime.team_ops import extract_turn_telemetry
from nika.skills.packs import load_specialist_packs
from nika.storage.db import ChildTaskSpec, NikaLedger, TaskRecord
from nika.workspace.workspace import WorkspaceMount, register_workspace_tools

from ..fixtures import (
    InMemoryFeishuDocStore,
    LocalPocketContractServer,
    init_git_repo,
)
from .harness_tools import MainSandboxState
from .repo_snapshot import live_path_env
from .schema import ExecutionArtifacts, RsiCase


def _link_host_tool_caches(base_td: Path) -> None:
    """Share content-addressed uv caches with isolated HOME to avoid re-downloads."""
    host_home = Path.home()
    for rel in (".cache/uv", ".local/share/uv"):
        src = host_home / rel
        dst = base_td / rel
        if src.is_dir() and not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.symlink_to(src, target_is_directory=True)


def _register_live_tools(
    ws: Path,
    base_td: Path,
    store: EventStore,
    ledger: NikaLedger,
    client: httpx.AsyncClient,
    *,
    extra_roots: Sequence[Path] = (),
) -> NikaToolRuntime:
    work_wiki = ws / "wiki_work"
    personal_wiki = ws / "wiki_personal"
    if not (work_wiki / ".git").exists():
        init_git_repo(work_wiki, {"README.md": "# Work Wiki\n"})
    if not (personal_wiki / ".git").exists():
        init_git_repo(personal_wiki, {"README.md": "# Personal Wiki\n"})
    scratch = ws / "scratch"
    scratch.mkdir(parents=True, exist_ok=True)
    _link_host_tool_caches(base_td)
    resolved_extra = tuple(r.resolve() for r in extra_roots)
    runtime = NikaToolRuntime()
    register_wiki_tools(
        runtime,
        WikiMount(work_wiki, personal_wiki, scratch_roots=(scratch,)),
        extra_read_roots=(ws, scratch, *resolved_extra),
    )
    register_session_tools(runtime, store, ledger)
    register_workspace_tools(
        runtime,
        WorkspaceMount(
            roots=(ws, *resolved_extra),
            scratch_roots=(scratch,),
            denied_write_roots=(work_wiki, personal_wiki),
        ),
        base_env={**live_path_env(), "HOME": str(base_td)},
    )
    register_feishu_doc_tools(runtime, InMemoryFeishuDocStore())
    register_pocket_tools(
        runtime, PocketRpcClient("http://pocket.local", "pkt_tok", client)
    )
    return runtime


async def _seed_prior_agent_session(
    ledger: NikaLedger,
    store: EventStore,
    thread_key: str,
    raw_seed: str,
) -> None:
    if not raw_seed:
        return
    seed: dict[str, Any] = json.loads(raw_seed)
    spec = SpecialistId(str(seed["specialist"]))
    prompt = str(seed["prompt"])
    reply = str(seed["reply"])
    rep_status = ReportStatus(str(seed.get("report_status", "done")))
    await ledger.ensure_thread(thread_key=thread_key, source="web")
    child = await ledger.create_card_agent_task(
        ChildTaskSpec(
            parent_task_id=None,
            origin_event_id="ev_seed_prior",
            origin_call_id="seed_prior_1",
            thread_key=thread_key,
            kind=TaskKind.INGRESS,
            specialist=spec,
            depth=0,
            prompt=prompt,
            reply_target=None,
        )
    )
    await store.append(
        child.session_id,
        0,
        1,
        [
            NewEvent(
                event_type=EventType.USER_MESSAGE,
                turn=1,
                step=0,
                payload={"message": {"role": "user", "content": prompt}},
            ),
            NewEvent(
                event_type=EventType.ASSISTANT_MESSAGE,
                turn=1,
                step=1,
                payload={"message": {"role": "assistant", "content": reply}},
            ),
        ],
    )
    await ledger.record_report(child.task_id, rep_status, reply)
    await ledger.set_task_status(child.task_id, TaskStatus.DONE)


def _parse_json_args(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


async def _collect_live_artifacts(
    ledger: NikaLedger,
    store: EventStore,
    thread_key: str,
    *,
    turns_out: list[dict[str, Any]],
    flat_replies: list[str],
    setup_meta: Mapping[str, str],
) -> ExecutionArtifacts:
    tasks = await ledger.list_tasks_for_thread(thread_key)
    state = MainSandboxState([], [], [], [], [])
    trace: list[str] = []
    reports: list[dict[str, str]] = []
    child_summaries: list[dict[str, Any]] = []
    seen_sessions: set[str] = set()
    for task in tasks:
        if task.session_id in seen_sessions:
            continue
        seen_sessions.add(task.session_id)
        events = await store.load_surface(task.session_id)
        _harvest_session_traces(
            task, events, state=state, trace=trace, reports=reports
        )
    for task in tasks:
        if task.specialist != SpecialistId.MAIN:
            events = await store.load_surface(task.session_id)
            tel = extract_turn_telemetry(events)
            child_summaries.append(
                {
                    "specialist": str(task.specialist),
                    "kind": task.kind.value,
                    "status": task.status.value,
                    "report_status": (
                        task.report_status.value if task.report_status else ""
                    ),
                    "prompt": task.prompt,
                    "summary": task.summary or "",
                    "tools": dict(tel.tool_counts),
                    "files_touched": list(tel.files_touched),
                    "wiki_revs": list(tel.wiki_revs),
                }
            )
    merged_meta = dict(setup_meta)
    merged_meta["dispatch_steps_json"] = json.dumps(state.dispatch_steps)
    merged_meta["team_ctl_calls_json"] = json.dumps(
        state.team_ctl_calls, ensure_ascii=False
    )
    merged_meta["skill_view_calls_json"] = json.dumps(
        state.skill_view_calls, ensure_ascii=False
    )
    merged_meta["live_child_tasks_json"] = json.dumps(
        child_summaries, ensure_ascii=False
    )
    return ExecutionArtifacts(
        turns=tuple(turns_out),
        flat_replies=tuple(flat_replies),
        tool_trace=tuple(trace),
        reports=tuple(reports),
        dispatch_calls=tuple(state.dispatch_calls),
        consult_calls=tuple(state.consult_calls),
        setup_meta=merged_meta,
    )


def _harvest_session_traces(
    task: TaskRecord,
    events: Sequence[Any],
    *,
    state: MainSandboxState,
    trace: list[str],
    reports: list[dict[str, str]],
) -> None:
    spec_name = str(task.specialist)
    for tr in project_traces(events):
        if not isinstance(tr, ToolCallTrace):
            continue
        parsed = _parse_json_args(tr.arguments)
        res_preview = str(tr.result or "")[:180]
        trace.append(
            f"[{spec_name}] {tr.name}@step{tr.step}({tr.arguments[:120]}) "
            f"-> {res_preview}"
        )
        if task.specialist != SpecialistId.MAIN:
            continue
        if tr.name in ("message_peer", "dispatch_task"):
            state.dispatch_calls.append(parsed)
            state.dispatch_steps.append(tr.step)
        elif tr.name == "team_ctl":
            state.team_ctl_calls.append(parsed)
        elif tr.name == "consult_peer":
            state.consult_calls.append(parsed)
        elif tr.name == "skill_view":
            state.skill_view_calls.append(str(parsed.get("name", "")))
        elif tr.name == "report_task":
            reports.append(
                {
                    "status": str(parsed.get("status", "")),
                    "summary": str(parsed.get("summary", "")),
                    "target": str(parsed.get("target", "")),
                }
            )


async def execute_live_scheduler_case(
    case: RsiCase,
    provider: ModelProvider,
    repo_root: Path,
    ws: Path,
    base_td: Path,
    setup_meta: Mapping[str, str],
    *,
    turn_timeout: float = 420.0,
) -> ExecutionArtifacts:
    """Run one RsiCase through real NikaScheduler with live sub-specialists."""
    db_path = base_td / "live_nika.db"
    ledger = NikaLedger(db_path)
    raw_store = SQLiteEventStore(str(db_path))
    store = ProvenanceEventStore(raw_store)
    srv = LocalPocketContractServer(agent_token="pkt_tok")
    tx = RecordedFeishuTransport()
    thread_key = f"web:rsi_{case.case_id}"
    turns_out: list[dict[str, Any]] = []
    flat_replies: list[str] = []
    try:
        async with httpx.AsyncClient(
            transport=srv.asgi_transport(), base_url="http://pocket.local"
        ) as client:
            runtime = _register_live_tools(
                ws, base_td, store, ledger, client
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
                    feishu_transport=tx,
                    memory_dir=mem_dir,
                )
            )
            try:
                await ledger.ensure_thread(thread_key=thread_key, source="web")
                await ledger.set_thread_workspace(thread_key, str(ws))
                await _seed_prior_agent_session(
                    ledger,
                    store,
                    thread_key,
                    setup_meta.get("seed_agent_session_json", ""),
                )
                for idx, prompt in enumerate(case.turns, 1):
                    task_id = await sched.ingest(
                        IngressEnvelope(
                            event_id=f"ev_{case.case_id}_{idx}",
                            source="web",
                            thread_key=thread_key,
                            prompt=prompt,
                            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                        )
                    )
                    err_str: str | None = None
                    try:
                        await asyncio.wait_for(
                            sched.drain(), timeout=turn_timeout
                        )
                    except TimeoutError:
                        err_str = f"live turn exceeded {turn_timeout}s"
                    settled = await ledger.get_task(task_id)
                    reply = (settled.summary or "") if settled else ""
                    if settled and (
                        settled.report_status == ReportStatus.HANDOFF
                    ):
                        child = await ledger.get_handoff_child(settled.task_id)
                        if child and child.summary:
                            reply = f"{reply}\n{child.summary}".strip()
                    flat_replies.append(reply)
                    turns_out.append(
                        {
                            "turn": idx,
                            "user": prompt,
                            "assistant": [reply],
                            "status": (
                                settled.status.value if settled else "missing"
                            ),
                            "error": err_str,
                        }
                    )
                return await _collect_live_artifacts(
                    ledger,
                    store,
                    thread_key,
                    turns_out=turns_out,
                    flat_replies=flat_replies,
                    setup_meta=setup_meta,
                )
            finally:
                await sched.close()
    finally:
        raw_store.close()
        await ledger.close()
