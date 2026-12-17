"""Tools Wiki regression scenarios consolidated from Rounds 1-10."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import (
    CandidateRequest,
    Completed,
    Event,
    EventType,
    FinalMessage,
    FinishReason,
    ModelProvider,
    ModelResponse,
    SkillRegistry,
    SQLiteEventStore,
    SurfaceOp,
    ToolCall,
    ToolEffect,
    ToolExecutionMode,
    UncertainSettled,
)

from nika.config import (
    NikaConfig,
    RuntimePathsConfig,
    SpecialistRouteConfig,
    WikiRepoConfig,
    WorkspaceConfig,
)
from nika.contracts import (
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SessionIdentity,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.core.markdown_sections import find_h2_indices, h2_outline
from nika.core.tool_provenance import ProvenanceEventStore
from nika.core.tools import NikaToolRuntime
from nika.daemon.assembly import (
    ALL_DECLARED_TOOLS,
    _assemble_serve_tool_runtime,
    _load_serve_packs,
    _register_configured_pocket_tools,
    _register_configured_wiki_tools,
    _serve_available_tool_names,
    _serve_specialist_tools,
)
from nika.im.feishu import (
    FeishuAdapter,
    FeishuInboundEvent,
    LiveStatusCardSession,
    RecordedFeishuTransport,
)
from nika.im.feishu_doc import (
    LarkCliFeishuDocTransport,
    register_feishu_doc_tools,
)
from nika.im.lark_tools import CliResult
from nika.im.pocket import (
    PocketAdapter,
    PocketAdapterDeps,
    PocketCallbackNotice,
    PocketRpcClient,
    PocketWebhookRequest,
    _valid_callback_url,
    register_pocket_tools,
)
from nika.memory import wiki as wiki_module
from nika.memory.wiki import WikiMount, format_read_slice, register_wiki_tools
from nika.memory.wiki_registry import WikiRegistry
from nika.runtime.delivery import SchedulerDeps, TaskDeliveryOwner
from nika.runtime.scheduler import ORCHESTRATION_TOOLS, NikaScheduler
from nika.runtime.sessions import iter_surface_messages
from nika.skills.packs import load_specialist_packs
from nika.storage.db import NikaLedger
from nika.workspace.extensions import FilesystemExtensionEngine
from nika.workspace.workspace import WorkspaceMount, register_workspace_tools
from tests.support import (
    REPO_ROOT,
    InMemoryFeishuDocStore,
    LocalPocketContractServer,
    ScriptedModelProvider,
    assert_process_died,
    build_ledger_store,
    init_git_repo,
    load_integration_packs,
    register_integration_tools,
)


class _SlowProvider:
    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del request, attempt
        self.started.set()
        await cancel.wait()
        return ModelResponse(finish_reason=FinishReason.CANCELLED)


@dataclass(frozen=True)
class _TestHarness:
    ledger: NikaLedger
    store: ProvenanceEventStore
    transport: RecordedFeishuTransport
    runtime: NikaToolRuntime
    scheduler: NikaScheduler
    feishu: FeishuAdapter

    async def close(self) -> None:
        await self.scheduler.close()
        await self.store.close()
        await self.ledger.close()


def _make_harness(
    tmp_path: Path,
    provider: ModelProvider,
    clock: Callable[[], float] | None = None,
) -> _TestHarness:
    storage = build_ledger_store(tmp_path / "nika.storage.db")
    ledger = storage.ledger
    store = storage.store
    transport = RecordedFeishuTransport()
    runtime = NikaToolRuntime()
    register_integration_tools(
        tmp_path,
        runtime,
        store,
        ledger,
        work_files={"projects/p.md": "# P\n## Info\nx=1\n"},
        personal_files={"notes/n.md": "# N\n"},
    )
    packs = load_integration_packs(runtime, extra_tools=("pocket",))
    deps = SchedulerDeps(
        ledger=ledger,
        store=store,
        provider=provider,
        runtime=runtime,
        packs=packs,
        feishu_transport=transport,
        clock=clock or asyncio.get_running_loop().time,
    )
    scheduler = NikaScheduler(deps)
    return _TestHarness(
        ledger,
        store,
        transport,
        runtime,
        scheduler,
        FeishuAdapter(scheduler=scheduler, allowlist=frozenset({"ou_owner"})),
    )


def _write_dispatch_packs(specs_dir: Path) -> None:
    specs_dir.mkdir(parents=True, exist_ok=True)
    (specs_dir / "SYSTEM.md").write_text("shared sp\n")
    (specs_dir / "main").mkdir()
    (specs_dir / "main" / "pack.toml").write_text(
        'schema = "nika.specialist/v1"\nname = "main"\nmin_nextloop = "1.3.3"\nevent_schema = "1.1"\ntools = ["message_peer"]\n'
    )
    (specs_dir / "main" / "AGENTS.md").write_text("main\n")
    (specs_dir / "coder").mkdir()
    (specs_dir / "coder" / "pack.toml").write_text(
        'schema = "nika.specialist/v1"\nname = "coder"\nmin_nextloop = "1.3.3"\nevent_schema = "1.1"\ntools = []\n'
    )
    (specs_dir / "coder" / "AGENTS.md").write_text("coder\n")


class _RoutingTestProvider:
    def __init__(self, slow_coder: _SlowProvider) -> None:
        self.slow_coder = slow_coder
        self.coder_block = True

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        sys_text = request.messages[0].content or ""
        if "coder" in sys_text:
            if self.coder_block:
                return await self.slow_coder.complete(
                    request, attempt=attempt, cancel=cancel
                )
            return ModelResponse(
                content="coder done", finish_reason=FinishReason.STOP
            )
        if any("[coder report:" in (m.content or "") for m in request.messages):
            return ModelResponse(
                content="all done", finish_reason=FinishReason.STOP
            )
        return ModelResponse(
            tool_calls=(
                ToolCall(
                    call_id="d1",
                    name="message_peer",
                    arguments='{"specialist":"coder","message":"fix bug","wait":true}',
                ),
            ),
            finish_reason=FinishReason.TOOL_CALLS,
        )


async def test_ledger_dedupe_and_single_active_task_race(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "nika.storage.db")
    try:
        target = ReplyTarget(kind=ReplyKind.FEISHU_CARD, channel_id="oc_1")
        env1 = IngressEnvelope(
            event_id="feishu:om_1",
            source=IngressSource.FEISHU,
            thread_key="feishu:dm:oc_1",
            prompt="first",
            reply_target=target,
        )
        env2 = IngressEnvelope(
            event_id="feishu:om_2",
            source=IngressSource.FEISHU,
            thread_key="feishu:dm:oc_1",
            prompt="second racing",
            reply_target=target,
        )
        d1 = await ledger.accept_ingress(env1)
        d_dup = await ledger.accept_ingress(env1)
        d2 = await ledger.accept_ingress(env2)
        assert d1.action == "start_new"
        assert d_dup.action == "duplicate"
        assert d2.action == "steer_active"
        assert d1.task is not None and d2.task is not None
        assert d2.task.task_id == d1.task.task_id
    finally:
        await ledger.close()


async def test_dual_wiki_search_guard_and_pack_load(tmp_path: Path) -> None:
    work_repo = tmp_path / "work"
    personal_repo = tmp_path / "personal"
    init_git_repo(
        work_repo,
        {
            "AGENTS.md": "# protected\n",
            "projects/alpha.md": "---\nid: project-alpha\n---\n# Alpha\n\n## Overview\nline1\n\n## Limits\nport=9477\nretry=3\n",
        },
    )
    init_git_repo(personal_repo, {"notes/reading.md": "# Reading\n"})
    runtime = NikaToolRuntime()
    register_wiki_tools(
        runtime, WikiMount(work=work_repo, personal=personal_repo)
    )
    packs = load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=ALL_DECLARED_TOOLS,
    )
    assert SpecialistId.MAIN in packs
    search_out = await runtime.invoke_direct(
        "wiki", {"action": "search", "query": "9477", "repo": "all"}
    )
    assert "work:projects/alpha.md" in search_out.content
    assert "## Limits" in search_out.content
    blocked = await runtime.invoke_direct(
        "wiki",
        {
            "action": "upsert",
            "repo": "work",
            "path": "AGENTS.md",
            "content": "hacked",
            "message": "bad",
        },
    )
    assert blocked.is_error is True


async def test_dual_wiki_upsert_and_revert_roundtrip(tmp_path: Path) -> None:
    work_repo = tmp_path / "work"
    personal_repo = tmp_path / "personal"
    init_git_repo(work_repo, {"projects/alpha.md": "# Alpha\n"})
    init_git_repo(personal_repo, {"notes/reading.md": "# Reading\n"})
    runtime = NikaToolRuntime()
    register_wiki_tools(
        runtime, WikiMount(work=work_repo, personal=personal_repo)
    )
    runtime.bind_session(
        SessionIdentity(
            session_id="s_wiki_rt",
            task_id="t_wiki_rt",
            specialist=SpecialistId.MAIN,
            kind=TaskKind.INGRESS,
        )
    )
    upserted = await runtime.invoke_direct(
        "wiki",
        {
            "action": "upsert",
            "repo": "work",
            "path": "projects/beta.md",
            "content": "# Beta\nval=42\n",
            "message": "add beta",
        },
        session_id="s_wiki_rt",
    )
    assert upserted.is_error is False
    rev = upserted.content.split("rev ")[-1].strip().split()[0]
    assert (work_repo / "projects" / "beta.md").is_file()
    reverted = await runtime.invoke_direct(
        "wiki",
        {"action": "revert", "repo": "work", "rev": rev},
        session_id="s_wiki_rt",
    )
    assert reverted.is_error is False
    assert not (work_repo / "projects" / "beta.md").exists()


async def test_live_status_card_throttles_burst_patches() -> None:
    tx = RecordedFeishuTransport()
    now_t = [10.0]
    card = LiveStatusCardSession(
        transport=tx, channel_id="oc_t", clock=lambda: now_t[0]
    )
    await card.emit_progress("step 1")
    now_t[0] = 10.6
    await card.emit_progress("step 2 burst")
    now_t[0] = 11.4
    await card.emit_progress("step 3 burst")
    assert len(tx.patched_cards) == 0
    now_t[0] = 12.1
    await card.emit_progress("step 4 allowed")
    assert len(tx.patched_cards) == 1
    await card.finalize("done")
    assert tx.final_card_texts[-1] == "done"


async def test_feishu_allowlist_turn_and_session_recall(tmp_path: Path) -> None:
    clock_now = [100.0]
    provider = ScriptedModelProvider(
        [
            ModelResponse(
                tool_calls=(
                    ToolCall(
                        call_id="c1",
                        name="wiki",
                        arguments=(
                            '{"action":"search","query":"x=1","repo":"work"}'
                        ),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            ),
            ModelResponse(
                content="查到了：x=1", finish_reason=FinishReason.STOP
            ),
        ],
        on_call=lambda idx: clock_now.__setitem__(0, 100.0 + idx * 3.0),
    )
    h = _make_harness(tmp_path, provider, clock=lambda: clock_now[0])
    try:
        denied = await h.feishu.handle_event(
            FeishuInboundEvent("om_unauth", "ou_stranger", "oc_dm", text="hi")
        )
        assert denied is False
        assert len(provider.requests) == 0
        accepted = await h.feishu.handle_event(
            FeishuInboundEvent("om_ok1", "ou_owner", "oc_dm", text="查一下 P")
        )
        assert accepted is True
        await h.scheduler.drain()
        assert len(h.transport.created_cards) == 1
        assert any(("Step 2" in txt for _, txt in h.transport.patched_cards))
        assert "x=1" in h.transport.final_card_texts[-1]
        recent_out = await h.runtime.invoke_direct(
            "session_ctl", {"action": "recent"}
        )
        assert "查到了：x=1" in recent_out.content
        assert "feishu:dm:oc_dm" in recent_out.content
    finally:
        await h.close()


async def test_feishu_stop_cancels_active_turn(tmp_path: Path) -> None:
    slow = _SlowProvider()
    h = _make_harness(tmp_path, slow)
    try:
        await h.feishu.handle_event(
            FeishuInboundEvent(
                "om_slow", "ou_owner", "oc_dm", thread_id="omt_s", text="慢任务"
            )
        )
        await asyncio.wait_for(slow.started.wait(), timeout=2.0)
        stopped = await h.feishu.handle_event(
            FeishuInboundEvent(
                "om_stop", "ou_owner", "oc_dm", thread_id="omt_s", text="/stop"
            )
        )
        assert stopped is True
        await h.scheduler.drain()
        tasks = await h.ledger.list_tasks_for_thread("feishu:thread:omt_s")
        assert tasks[-1].status == TaskStatus.FAILED
        h.scheduler.set_provider(
            ScriptedModelProvider(
                [ModelResponse(content="ok2", finish_reason=FinishReason.STOP)]
            )
        )
        await h.feishu.handle_event(
            FeishuInboundEvent(
                "om_next", "ou_owner", "oc_dm", thread_id="omt_s", text="新问题"
            )
        )
        await h.scheduler.drain()
        after = await h.ledger.list_tasks_for_thread("feishu:thread:omt_s")
        assert len(after) == 2 and after[-1].status == TaskStatus.DONE
    finally:
        await h.close()


async def test_wiki_blocks_dotdot_casefold_symlink_and_protected_revert(
    tmp_path: Path,
) -> None:
    work_repo = tmp_path / "work"
    seed_rev = init_git_repo(
        work_repo,
        {"AGENTS.md": "# protected\n", "projects/alpha.md": "# Alpha\n"},
    )
    init_git_repo(tmp_path / "personal", {"notes/n.md": "# N\n"})
    (work_repo / "notes").mkdir(parents=True, exist_ok=True)
    (work_repo / "notes" / "sym.md").symlink_to(work_repo / "AGENTS.md")
    runtime = NikaToolRuntime()
    register_wiki_tools(
        runtime, WikiMount(work=work_repo, personal=tmp_path / "personal")
    )
    bad_paths = (
        "notes/../.git/config",
        "notes/../AGENTS.md",
        "agents.md",
        ".",
        "notes/sym.md",
    )
    results = [
        await runtime.invoke_direct(
            "wiki",
            {"action": "upsert", "repo": "work", "path": p, "content": "x"},
        )
        for p in bad_paths
    ]
    assert all(r.is_error for r in results)
    rev_res = await runtime.invoke_direct(
        "wiki", {"action": "revert", "repo": "work", "rev": seed_rev}
    )
    assert rev_res.is_error is True and (work_repo / "AGENTS.md").is_file()
    null_read = await runtime.invoke_direct(
        "read",
        {
            "path": "work:projects/alpha.md",
            "start_line": None,
            "end_line": None,
        },
    )
    assert null_read.is_error is False and "# Alpha" in null_read.content


async def test_dispatch_preserves_child_active_task_and_single_dm_card(
    tmp_path: Path,
) -> None:
    _write_dispatch_packs(tmp_path / "specialists")
    ledger = NikaLedger(tmp_path / "nika.storage.db")
    store = SQLiteEventStore(str(tmp_path / "nika.storage.db"))
    tx = RecordedFeishuTransport()
    packs = load_specialist_packs(
        tmp_path / "specialists", available_tools=ORCHESTRATION_TOOLS
    )
    router = _RoutingTestProvider(_SlowProvider())
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=router,
            runtime=NikaToolRuntime(),
            packs=packs,
            feishu_transport=tx,
        )
    )
    feishu = FeishuAdapter(scheduler=sched, allowlist=frozenset({"ou_owner"}))
    try:
        await feishu.handle_event(
            FeishuInboundEvent(
                "om_t1", "ou_owner", "oc_dm", thread_id="omt_ex", text="修 bug"
            )
        )
        await asyncio.wait_for(router.slow_coder.started.wait(), timeout=2.0)
        await asyncio.sleep(0.05)
        active = await ledger.get_active_task("feishu:thread:omt_ex")
        assert active is not None and active.specialist == SpecialistId.MAIN
        focus = await ledger.get_focus_specialist("feishu:thread:omt_ex")
        assert focus == "coder"
        await sched.stop("feishu:thread:omt_ex")
        await sched.drain()
        router.coder_block = False
        await feishu.handle_event(
            FeishuInboundEvent("om_dm1", "ou_owner", "oc_dm2", text="修 bug")
        )
        await sched.drain()
        dm2_cards = [c for c in tx.created_cards if c[1] == "om_dm1"]
        assert len(dm2_cards) == 1
    finally:
        await sched.close()
        store.close()
        await ledger.close()


async def test_queued_steer_and_resume_decision_delivery(
    tmp_path: Path,
) -> None:
    seen_prompts: list[str] = []

    class RecordingProvider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            joined = "\n".join(m.content or "" for m in request.messages)
            seen_prompts.append(joined)
            await asyncio.sleep(0.03)
            return ModelResponse(
                content="done", finish_reason=FinishReason.STOP
            )

    h = _make_harness(tmp_path, RecordingProvider())
    try:
        target = ReplyTarget(kind=ReplyKind.FEISHU_CARD, channel_id="oc_q")
        await h.scheduler.ingest(
            IngressEnvelope(
                "feishu:q1",
                IngressSource.FEISHU,
                "feishu:dm:oc_q",
                "first_msg",
                target,
            )
        )
        await h.scheduler.ingest(
            IngressEnvelope(
                "feishu:q2",
                IngressSource.FEISHU,
                "feishu:dm:oc_q",
                "second_queued_msg",
                target,
            )
        )
        await h.scheduler.drain()
        combined = "\n".join(seen_prompts)
        assert "first_msg" in combined and "second_queued_msg" in combined
    finally:
        await h.close()


async def test_live_card_finalized_guard_and_skill_allowlist(
    tmp_path: Path,
) -> None:
    tx = RecordedFeishuTransport()
    now_t = [10.0]
    card = LiveStatusCardSession(
        transport=tx, channel_id="oc_f", clock=lambda: now_t[0]
    )
    await card.finalize("final answer")
    now_t[0] = 25.0
    await card.emit_progress("stale late progress")
    assert tx.final_card_texts[-1] == "final answer"
    extra_skills = tmp_path / "skills"
    (extra_skills / "wiki").mkdir(parents=True)
    (extra_skills / "wiki" / "SKILL.md").write_text(
        "---\nname: wiki\ndescription: w\nrequires_tools: [wiki, read]\n---\nbody\n"
    )
    (extra_skills / "feishu_doc").mkdir(parents=True)
    (extra_skills / "feishu_doc" / "SKILL.md").write_text(
        "---\nname: feishu_doc\ndescription: d\nrequires_tools: [feishu_doc]\n---\nbody\n"
    )
    (extra_skills / "team_ops").mkdir(parents=True)
    (extra_skills / "team_ops" / "SKILL.md").write_text(
        "---\nname: team_ops\ndescription: t\n"
        "requires_tools: [message_peer, team_ctl, consult_peer, report_task]\n"
        "---\nbody\n"
    )
    (extra_skills / "doc_craft").mkdir(parents=True)
    (extra_skills / "doc_craft" / "SKILL.md").write_text(
        "---\nname: doc_craft\ndescription: dc\n"
        "requires_tools: [wiki]\n"
        "---\nbody\n"
    )
    (extra_skills / "shard_merge").mkdir(parents=True)
    (extra_skills / "shard_merge" / "SKILL.md").write_text(
        "---\nname: shard_merge\ndescription: sm\n"
        "requires_tools: [shard_merge]\n---\nbody\n"
    )
    (extra_skills / "secret_other").mkdir(parents=True)
    (extra_skills / "secret_other" / "SKILL.md").write_text(
        "---\nname: secret_other\ndescription: s\n---\nbody\n"
    )
    packs = load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=(
            "wiki",
            "read",
            "write",
            "edit",
            "grep",
            "bash",
            "device_link",
            "device_transfer",
            "pocket",
            "feishu_doc",
            "session_ctl",
            "shard_merge",
            "lark_read",
            "lark_full",
            "watch_ctl",
            "schedule_ctl",
            "search_trace",
            "git_host_push",
            *ORCHESTRATION_TOOLS,
        ),
        shared_skills_dir=extra_skills,
    )
    reg = packs[SpecialistId.MAIN].skill_registry
    assert reg is not None
    assert [s.name for s in reg.list()] == [
        "feishu_doc",
        "shard_merge",
        "team_ops",
        "wiki",
    ]


async def test_resume_decision_runs_fresh_turn_not_replay(
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    class TwoTurnProvider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            calls.append(request.messages[-1].content or "")
            return ModelResponse(content="ans", finish_reason=FinishReason.STOP)

    h = _make_harness(tmp_path, TwoTurnProvider())
    try:
        await h.feishu.handle_event(
            FeishuInboundEvent("om_r1", "ou_owner", "oc_r", text="turn1_ask")
        )
        await h.scheduler.drain()
        tasks = await h.ledger.list_tasks_for_thread("feishu:dm:oc_r")
        tid = tasks[0].task_id
        await h.ledger.record_report(
            tid, ReportStatus.NEED_DECISION, "pick one"
        )
        await h.ledger.settle_delivered(tid, "fm_1", "pick one")
        with h.ledger._write_tx() as conn:
            conn.execute(
                "UPDATE threads SET active_task_id = ? WHERE thread_key = ?",
                (tid, "feishu:dm:oc_r"),
            )
        await h.feishu.handle_event(
            FeishuInboundEvent("om_r2", "ou_owner", "oc_r", text="turn2_choice")
        )
        await h.scheduler.drain()
        assert any(c.endswith("\nturn1_ask") for c in calls)
        assert any(c.endswith("\nturn2_choice") for c in calls)
    finally:
        await h.close()


def test_h2_outline_tracks_fence_runs_and_commonmark_indent() -> None:
    lines = [
        "## Before",
        "````markdown",
        "```",
        "## Hidden short close",
        "```` trailing",
        "## Hidden trailing close",
        "````",
        "## After",
        "    ```",
        "## Outside indented fence",
    ]
    assert h2_outline(lines) == [
        (0, "## Before"),
        (7, "## After"),
        (9, "## Outside indented fence"),
    ]


def test_h2_outline_rejects_backtick_in_backtick_fence_info() -> None:
    lines = [
        "```python`",
        "## Visible Before",
        "```",
        "## Hidden In Real Fence",
        "```",
        "## Visible Middle",
        "~~~text`",
        "## Hidden In Tilde Fence",
        "~~~",
        "## Visible After",
    ]
    assert h2_outline(lines) == [
        (1, "## Visible Before"),
        (5, "## Visible Middle"),
        (9, "## Visible After"),
    ]


def test_wiki_h2_toc_ignores_headings_inside_fences() -> None:
    lines = [
        "## Real One",
        "````markdown",
        "## Fake Backtick",
        "```",
        "## Still Fake Backtick",
        "````",
        "## Real Two",
        "~~~text",
        "## Fake Tilde",
        "~~~",
        "## Real Three",
    ]
    toc = "\n".join(wiki_module._h2_toc(lines))
    assert "## Real One" in toc
    assert "## Real Two" in toc
    assert "## Real Three" in toc
    assert "Fake" not in toc


def test_wiki_search_skips_symlinked_files(tmp_path: Path) -> None:
    root = tmp_path / "work"
    init_git_repo(root, {"safe.md": "needle from safe file\n"})
    outside = tmp_path / "outside.md"
    outside.write_text("needle from OUTSIDE_SECRET\n", encoding="utf-8")
    (root / "escape.md").symlink_to(outside)
    hits = wiki_module._search_single_repo("work", root, ("needle",))
    rendered = "\n".join((text for _, text in hits))
    assert "work:safe.md" in rendered
    assert "escape.md" not in rendered
    assert "OUTSIDE_SECRET" not in rendered


def test_wiki_git_run_enforces_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "work"
    init_git_repo(root, {"note.md": "hello\n"})
    real_run = subprocess.run
    timeouts: list[float | None] = []

    def _recording_run(
        cmd: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        timeouts.append(kwargs.get("timeout"))
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "run", _recording_run)
    wiki_module._git_run(root, ("status", "--porcelain"))
    assert timeouts == [30.0]


@pytest.mark.parametrize("fail_op", ["add", "status", "commit"])
@pytest.mark.parametrize("file_mode", ["new", "existing"])
def test_wiki_upsert_restores_and_unstages_on_git_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fail_op: str,
    file_mode: str,
) -> None:
    existing = file_mode == "existing"
    rel_path = "projects/note.md" if existing else "projects/new.md"
    files = {"README.md": "seed\n"}
    if existing:
        files[rel_path] = "original\n"
    root = tmp_path / "work"
    init_git_repo(root, files)
    target = root / rel_path
    original_git_run = wiki_module._git_run

    def _fail_git(cwd: Path, args: Sequence[str]) -> str:
        if args[0] == fail_op:
            raise subprocess.CalledProcessError(1, ["git", *args])
        return original_git_run(cwd, args)

    monkeypatch.setattr(wiki_module, "_git_run", _fail_git)
    with pytest.raises(subprocess.CalledProcessError):
        wiki_module._upsert_sync(
            root,
            wiki_module.WikiUpsertSpec(
                repo_name="work",
                rel_path=rel_path,
                content="updated\n",
                message="test",
            ),
        )
    assert target.exists() is existing
    if existing:
        assert target.read_text(encoding="utf-8") == "original\n"
    cached = subprocess.run(
        ["git", "diff", "--cached", "--name-only", "--", rel_path],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert cached == ""


def test_format_read_slice_rejects_files_over_four_mib(tmp_path: Path) -> None:
    target = tmp_path / "large.md"
    with target.open("wb") as stream:
        stream.truncate(4 * 1024 * 1024 + 1)
    with pytest.raises(ValueError, match="4 MiB"):
        format_read_slice(target, None, None)


def test_wiki_search_refiner_is_registered(tmp_path: Path) -> None:
    runtime = NikaToolRuntime()
    register_wiki_tools(
        runtime,
        WikiMount(work=tmp_path / "work", personal=tmp_path / "personal"),
    )
    call = ToolCall(
        call_id="wiki-search",
        name="wiki",
        arguments='{"action":"search","query":"hello","repo":"all"}',
    )
    validated, issues = runtime.validate([call])
    assert not issues
    assert len(validated) == 1
    spec = validated[0].spec
    assert spec.mode == ToolExecutionMode.PARALLEL
    assert spec.effect == ToolEffect.READ_ONLY
    assert spec.resources == ()


def test_iter_surface_messages_skips_malformed_message_rows() -> None:

    def _event(seq: int, message: dict[str, str]) -> Event:
        return Event(
            session_id="session",
            seq=seq,
            turn=1,
            step=0,
            attempt=1,
            writer_epoch=1,
            event_id=f"event-{seq}",
            event_type=EventType.USER_MESSAGE,
            surface_op=SurfaceOp.APPEND,
            payload={"message": message},
            occurred_at="2026-11-28T00:00:00Z",
        )

    events = [
        _event(1, {"content": "missing role"}),
        _event(2, {"role": "user", "content": "valid message"}),
    ]
    assert iter_surface_messages(events) == [
        (1, "2026-11-28T00:00:00Z", "user", "valid message")
    ]


def test_wiki_search_skips_cyclic_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "work"
    init_git_repo(root, {"safe.md": "needle from safe file\n"})
    (root / "cycle.md").symlink_to("cycle.md")
    hits = wiki_module._search_single_repo("work", root, ("needle",))
    assert len(hits) == 1
    assert "work:safe.md" in hits[0][1]


def test_wiki_search_skips_markdown_directories(tmp_path: Path) -> None:
    root = tmp_path / "work"
    init_git_repo(root, {"safe.md": "needle from safe file\n"})
    (root / "directory.md").mkdir()
    hits = wiki_module._search_single_repo("work", root, ("needle",))
    assert len(hits) == 1
    assert "work:safe.md" in hits[0][1]


class _EchoProvider:
    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        text = request.messages[-1].content or ""
        if "LOCK_ERR" in text:
            return ModelResponse(
                content="ERROR: 409 CLOUD_LOCKED on alarm",
                finish_reason=FinishReason.STOP,
            )
        return ModelResponse(
            content=f"completed: {text[:40]}", finish_reason=FinishReason.STOP
        )


@dataclass(frozen=True)
class _PocketTestHarness:
    ledger: NikaLedger
    store: ProvenanceEventStore
    client: httpx.AsyncClient
    tx: RecordedFeishuTransport
    adapter: PocketAdapter
    sched: NikaScheduler

    async def close(self) -> None:
        await self.sched.close()
        await self.client.aclose()
        await self.store.close()
        await self.ledger.close()


def _make_pocket_harness(
    tmp_path: Path, server: LocalPocketContractServer
) -> _PocketTestHarness:
    storage = build_ledger_store(tmp_path / "nika.storage.db")
    ledger = storage.ledger
    store = storage.store
    client = httpx.AsyncClient(
        transport=server.asgi_transport(), base_url="http://pocket.local"
    )
    tx = RecordedFeishuTransport()
    runtime = NikaToolRuntime()
    register_integration_tools(tmp_path, runtime, store, ledger)
    register_pocket_tools(
        runtime, PocketRpcClient("http://pocket.local", "pkt_tok", client)
    )
    packs = load_integration_packs(runtime)
    adapter = PocketAdapter(
        PocketAdapterDeps("wh_sec", client, tx, "oc_owner_dm")
    )
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=_EchoProvider(),
            runtime=runtime,
            packs=packs,
            feishu_transport=tx,
            pocket_callback_sender=adapter.deliver_callback,
        )
    )
    adapter.bind_scheduler(sched)
    return _PocketTestHarness(ledger, store, client, tx, adapter, sched)


async def _send_pocket_webhook(
    h: _PocketTestHarness, did: str, cbk: str, prompt: str
) -> bool:
    ok = await h.adapter.handle_webhook(
        "Bearer wh_sec",
        PocketWebhookRequest(
            did,
            f"td_{did}",
            "@nika",
            prompt,
            "2026-11-25T08:00:00Z",
            f"http://pocket.local/v1/deliveries/{did}/result",
            cbk,
        ),
    )
    await h.sched.drain()
    return ok


class _NaturalLockSummaryProvider:
    def __init__(self) -> None:
        self.step = 0

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del request, attempt, cancel
        self.step += 1
        if self.step == 1:
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "c_lk",
                        "pocket",
                        '{"method":"todo.toggle","params":{"todo_id":"td_lk"}}',
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        return ModelResponse(
            content="该闹钟已在手机端上锁，无法远程关闭。",
            finish_reason=FinishReason.STOP,
        )


class _FlakyFeishuTransport(RecordedFeishuTransport):
    def __init__(self) -> None:
        super().__init__()
        self._failed_once = False

    async def send_card(self, channel_id: str, text: str) -> str:
        if not self._failed_once:
            self._failed_once = True
            raise RuntimeError("transient network drop")
        return await super().send_card(channel_id, text)


class _EscalationFailureTransport(RecordedFeishuTransport):
    async def send_card(self, channel_id: str, text: str) -> str:
        del channel_id, text
        raise RuntimeError("Feishu escalation failed")


async def test_workspace_edit_write_grep_and_path_guards(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    scratch = tmp_path / "scratch"
    ws.mkdir()
    scratch.mkdir()
    (ws / "AGENTS.md").write_text("# guard\n")
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime, WorkspaceMount(roots=(ws,), scratch_roots=(scratch,))
    )
    w_ok = await runtime.invoke_direct(
        "write", {"path": str(ws / "calc.py"), "content": "x = 1\ny = 2\n"}
    )
    e_ok = await runtime.invoke_direct(
        "edit",
        {"path": str(ws / "calc.py"), "old_text": "x = 1", "new_text": "x = 9"},
    )
    g_ok = await runtime.invoke_direct(
        "grep", {"pattern": "x = 9", "path": str(ws)}
    )
    assert (
        not w_ok.is_error
        and (not e_ok.is_error)
        and ("calc.py" in g_ok.content)
    )
    blocked = await runtime.invoke_direct(
        "write", {"path": str(ws / "AGENTS.md"), "content": "bad"}
    )
    assert blocked.is_error is True
    tt_scope = runtime.scope(
        SessionIdentity(
            "s_tt", "t_tt", SpecialistId.TOP_TALENT, TaskKind.DISPATCH
        ),
        frozenset({"write"}),
    )
    denied_ws = await tt_scope.execute(
        ToolCall("c1", "write", "{}"),
        {"path": str(ws / "nope.py"), "content": "1"},
        session_id="s_tt",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert getattr(denied_ws, "is_error", False) is True


async def test_workspace_bash_strips_secrets_and_kills_process_group(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    runtime = NikaToolRuntime()
    fake_env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "SAFE_KEY": "ok_visible",
        "NIKA_API_KEY": "secret_1",
        "FEISHU_APP_SECRET": "secret_2",
        "POCKET_TOKEN": "secret_3",
    }
    register_workspace_tools(
        runtime, WorkspaceMount(roots=(ws,)), base_env=fake_env
    )
    (ws / "test_env.py").write_text(
        "import os\ndef test_sanitized_environment():\n    assert os.environ['SAFE_KEY'] == 'ok_visible'\n    assert 'NIKA_API_KEY' not in os.environ\n    assert 'FEISHU_APP_SECRET' not in os.environ\n    assert 'POCKET_TOKEN' not in os.environ\n",
        encoding="utf-8",
    )
    env_out = await runtime.invoke_direct(
        "bash",
        {
            "command": f"{sys.executable} -m pytest -q test_env.py",
            "cwd": str(ws),
        },
    )
    assert env_out.is_error is False
    (ws / "notes.txt").write_text("follow me\n", encoding="utf-8")
    pid_file = ws / "grandchild.pid"
    cmd = f"tail -f {ws / 'notes.txt'} & echo $! > {pid_file}; tail -f {ws / 'notes.txt'}"
    timed_out = await runtime.invoke_direct(
        "bash", {"command": cmd, "timeout_seconds": 0.35}
    )
    assert timed_out.is_error is True
    grand_pid = int(pid_file.read_text().strip())
    await assert_process_died(grand_pid)


async def test_workspace_bash_runs_unrestricted_commands_on_host(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "ws"
    elsewhere = tmp_path / "elsewhere"
    workspace.mkdir()
    elsewhere.mkdir()
    marker = tmp_path / "outside-workspace.txt"
    code = (
        f"from pathlib import Path; Path({str(marker)!r})"
        ".write_text('raw-shell', encoding='utf-8')"
    )
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(workspace,)),
        base_env={"PATH": os.environ["PATH"]},
    )
    result = await runtime.invoke_direct(
        "bash",
        {
            "command": f"{sys.executable} -c {shlex.quote(code)}",
            "cwd": str(elsewhere),
        },
    )
    assert not result.is_error, result.content
    assert marker.read_text(encoding="utf-8") == "raw-shell"


async def test_feishu_doc_replace_section_and_mandatory_readback() -> None:
    initial = "# Architecture\n\n## Intro\nkeep intro\n\n## Rollout\nold rollout\n\n## Risks\nkeep risks\n"
    doc_store = InMemoryFeishuDocStore({"doc_1": initial})
    runtime = NikaToolRuntime()
    register_feishu_doc_tools(runtime, doc_store)
    ok = await runtime.invoke_direct(
        "feishu_doc",
        {
            "action": "replace_section",
            "doc_token": "doc_1",
            "heading": "Rollout",
            "content": "canary 10% -> 100%",
        },
    )
    assert ok.is_error is False
    updated = await doc_store.read_doc("doc_1")
    assert "## Intro\nkeep intro" in updated
    assert "## Rollout\ncanary 10% -> 100%" in updated
    assert "## Risks\nkeep risks" in updated
    doc_store.drop_writes()
    scoped = runtime.scope(
        SessionIdentity(
            "doc_drop", "task_drop", SpecialistId.CODER, TaskKind.DISPATCH
        ),
        frozenset({"feishu_doc"}),
    )
    failed = await scoped.execute(
        ToolCall("drop_write", "feishu_doc", "{}"),
        {
            "action": "replace_section",
            "doc_token": "doc_1",
            "heading": "Rollout",
            "content": "silent drop attempt",
        },
        session_id="doc_drop",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert isinstance(failed, UncertainSettled)
    assert "read-back" in failed.content.lower()


async def test_pocket_rpc_idempotency_conflict_and_cloud_locked() -> None:
    server = LocalPocketContractServer(agent_token="pkt_tok")
    server.seed_event("ev_1", "2026-11-25", ("09:00", "10:00", "Standup"))
    server.seed_todo("td_lock", "Wake alarm", locked=True)
    async with httpx.AsyncClient(
        transport=server.asgi_transport(), base_url="http://pocket.local"
    ) as client:
        runtime = NikaToolRuntime()
        register_pocket_tools(
            runtime, PocketRpcClient("http://pocket.local", "pkt_tok", client)
        )
        params = {
            "event_date": "2026-11-25",
            "start_hhmm": "09:30",
            "end_hhmm": "10:30",
            "title": "Overlap",
        }
        s1 = await runtime.invoke_direct(
            "pocket", {"method": "event.set", "params": params}
        )
        s2 = await runtime.invoke_direct(
            "pocket", {"method": "event.set", "params": params}
        )
        assert s1.is_error is False and s1.content == s2.content
        listed = await runtime.invoke_direct(
            "pocket",
            {
                "method": "event.list",
                "params": {
                    "start_date": "2026-11-25",
                    "end_date": "2026-11-25",
                },
            },
        )
        assert '"has_conflict": true' in listed.content.lower()
        locked_res = await runtime.invoke_direct(
            "pocket",
            {"method": "todo.toggle", "params": {"todo_id": "td_lock"}},
        )
        assert (
            locked_res.is_error is True
            and "409 CLOUD_LOCKED" in locked_res.content
        )


async def test_pocket_webhook_silent_boundary_and_409_expiry(
    tmp_path: Path,
) -> None:
    server = LocalPocketContractServer(agent_token="pkt_tok")
    server.seed_delivery("del_ok", "cbk_1")
    server.seed_delivery("del_exp", "cbk_2", status="EXPIRED")
    server.seed_delivery("del_alert", "cbk_3")
    h = _make_pocket_harness(tmp_path, server)
    try:
        assert await _send_pocket_webhook(
            h, "del_ok", "cbk_1", "整理今日待办摘要"
        )
        assert server.deliveries["del_ok"]["status"] == "COMPLETED"
        assert len(h.tx.created_cards) == 0
        await _send_pocket_webhook(h, "del_exp", "cbk_2", "整理昨日待办")
        assert len(h.tx.created_cards) == 0
        await _send_pocket_webhook(h, "del_alert", "cbk_3", "LOCK_ERR check")
        assert len(h.tx.created_cards) == 1
    finally:
        await h.close()


async def test_workspace_wiki_deny_macos_alias_and_grep_guards(
    tmp_path: Path,
) -> None:
    wiki_dir = tmp_path / "work_wiki"
    wiki_dir.mkdir()
    (wiki_dir / "note.md").write_text("# Wiki\n")
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("TOP_SECRET_LINE\n")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "escape_link.txt").symlink_to(outside)
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(tmp_path,), denied_write_roots=(wiki_dir,)),
    )
    denied = await runtime.invoke_direct(
        "write", {"path": str(wiki_dir / "note.md"), "content": "bypass"}
    )
    assert denied.is_error is True
    bad_rx = await runtime.invoke_direct(
        "grep", {"pattern": "[unclosed", "path": str(ws)}
    )
    assert bad_rx.is_error is True
    sym_grep = await runtime.invoke_direct(
        "grep", {"pattern": "TOP_SECRET_.*", "path": str(ws)}
    )
    assert sym_grep.content.startswith("No matches")
    null_bash = await runtime.invoke_direct(
        "bash", {"command": "echo ok", "timeout_seconds": None, "cwd": str(ws)}
    )
    assert null_bash.is_error is False and "ok" in null_bash.content


async def test_macos_tmp_alias_and_feishu_doc_fenced_h2() -> None:
    tmp_alias = Path("/tmp") / f"nika_alias_{os.getpid()}"
    tmp_alias.mkdir(exist_ok=True)
    try:
        rt_alias = NikaToolRuntime()
        register_workspace_tools(rt_alias, WorkspaceMount(roots=(tmp_alias,)))
        alias_w = await rt_alias.invoke_direct(
            "write", {"path": str(tmp_alias / "ok.txt"), "content": "hi"}
        )
        assert alias_w.is_error is False
    finally:
        for child in tmp_alias.glob("*"):
            child.unlink()
        tmp_alias.rmdir()
    fenced_doc = "# Guide\n\n## Setup\n```bash\n## comment inside fence\necho 1\n```\n\n## Target\nold\n"
    dstore = InMemoryFeishuDocStore({"d_fence": fenced_doc})
    rt = NikaToolRuntime()
    register_feishu_doc_tools(rt, dstore)
    f_res = await rt.invoke_direct(
        "feishu_doc",
        {
            "action": "replace_section",
            "doc_token": "d_fence",
            "heading": "Target",
            "content": "new",
        },
    )
    assert f_res.is_error is False
    after_doc = await dstore.read_doc("d_fence")
    assert "## comment inside fence\necho 1" in after_doc
    assert "## Target\nnew" in after_doc


async def test_pocket_non_json_502_and_structured_lock_escalation(
    tmp_path: Path,
) -> None:

    def _bad_gateway(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="<html>502 Bad Gateway</html>")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_bad_gateway),
        base_url="http://pocket.local",
    ) as bad_client:
        rpc = PocketRpcClient("http://pocket.local", "tok", bad_client)
        out = await rpc.call("event.list", {})
        assert isinstance(out, Completed)
        assert out.is_error is True and "502" in out.content
    server = LocalPocketContractServer(agent_token="pkt_tok")
    server.seed_todo("td_lk", "Alarm", locked=True)
    server.seed_delivery("del_nl", "cbk_nl")
    h = _make_pocket_harness(tmp_path, server)
    h.sched.set_provider(_NaturalLockSummaryProvider())
    try:
        await _send_pocket_webhook(h, "del_nl", "cbk_nl", "帮我关掉闹钟")
        assert len(h.tx.created_cards) == 1
    finally:
        await h.close()


async def test_bash_nan_symlink_loop_and_unbound_pocket(tmp_path: Path) -> None:
    real_ws = tmp_path / "real_ws"
    real_ws.mkdir()
    sym_root = tmp_path / "sym_root"
    sym_root.symlink_to(real_ws)
    (real_ws / "loop").symlink_to(real_ws)
    rt = NikaToolRuntime()
    register_workspace_tools(rt, WorkspaceMount(roots=(sym_root,)))
    nan_res = await rt.invoke_direct(
        "bash", {"command": "echo nope", "timeout_seconds": float("nan")}
    )
    assert nan_res.is_error is True and "finite" in nan_res.content
    loop_res = await rt.invoke_direct(
        "write", {"path": str(sym_root / "loop" / "x.txt"), "content": "x"}
    )
    assert loop_res.is_error is True and "Symlink" in loop_res.content
    async with httpx.AsyncClient() as client:
        adapter = PocketAdapter(
            PocketAdapterDeps("sec", client, RecordedFeishuTransport())
        )
        req = PocketWebhookRequest(
            "d1",
            "t1",
            "@nika",
            "hi",
            "2026-11-25T08:00:00Z",
            "http://x/cb",
            "k",
        )
        with pytest.raises(RuntimeError, match="not bound"):
            await adapter.accept_verified_webhook(req)


async def test_deliver_retry_preserves_receipts_and_lock(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "retry.db")
    store = SQLiteEventStore(str(tmp_path / "retry.db"))
    rt = NikaToolRuntime()
    tx = _FlakyFeishuTransport()
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="feishu:om_retry",
                source=IngressSource.FEISHU,
                thread_key="feishu:dm:oc_retry",
                prompt="hi",
                reply_target=ReplyTarget(
                    kind=ReplyKind.FEISHU_CARD, channel_id="oc_retry"
                ),
            )
        )
        assert dec.task is not None
        rt.record_wiki_receipt(
            dec.task.session_id, "📝 Wiki: work:a.md · rev 1"
        )
        rt.record_cloud_locked(dec.task.session_id)
        deps = SchedulerDeps(ledger, store, _EchoProvider(), rt, {}, tx)
        owner = TaskDeliveryOwner(dec.task, deps)
        await owner.deliver(
            FinalMessage("fm_1", dec.task.session_id, 1, 1, "done")
        )
        pending = await ledger.list_pending_outbox()
        assert len(pending) == 1 and pending[0].attempts == 1
        assert "rev 1" in pending[0].footer
        assert rt.get_wiki_receipts(dec.task.session_id) == ()
        assert rt.is_cloud_locked(dec.task.session_id) is False
        sched = NikaScheduler(deps)
        try:
            await sched.recover()
        finally:
            await sched.close()
        assert await ledger.list_pending_outbox() == ()
        assert "rev 1" in tx.last_footer
    finally:
        store.close()
        await ledger.close()


def test_h2_indices_preserve_feishu_arbitrary_fence_indent() -> None:
    lines = [
        "\t````markdown",
        "## Hidden backtick",
        "```",
        "## Still hidden backtick",
        "````",
        "    ~~~text",
        "## Hidden tilde",
        "~~~",
        "## Visible",
    ]
    assert find_h2_indices(lines) == [8]


async def test_feishu_doc_long_fence_does_not_close_on_short_run() -> None:
    initial = "# Guide\n\n## Setup\n````markdown\n```\n## not a heading\n```\n````\n\n## Target\nold\n"
    store = InMemoryFeishuDocStore({"doc_long_fence": initial})
    runtime = NikaToolRuntime()
    register_feishu_doc_tools(runtime, store)
    result = await runtime.invoke_direct(
        "feishu_doc", {"action": "read", "doc_token": "doc_long_fence"}
    )
    assert result.is_error is False
    assert result.content.startswith("[H2 Sections: Setup, Target]")


async def test_feishu_doc_append_rejects_duplicate_normalized_heading() -> None:
    initial = "# Doc\n\n## Existing\nkeep\n"
    store = InMemoryFeishuDocStore({"doc_duplicate": initial})
    runtime = NikaToolRuntime()
    register_feishu_doc_tools(runtime, store)
    result = await runtime.invoke_direct(
        "feishu_doc",
        {
            "action": "append",
            "doc_token": "doc_duplicate",
            "heading": "## Existing",
            "content": "duplicate body",
        },
    )
    assert result.is_error is True
    assert "already exists" in result.content
    assert await store.read_doc("doc_duplicate") == initial


async def test_feishu_doc_replace_preserves_untouched_source_spans() -> None:
    initial = "# Doc\n\n\n## Keep\n  indented\n\n\n## Target\nold\n\n## After\n\tkeep tab  \n\n"
    expected = "# Doc\n\n\n## Keep\n  indented\n\n\n## Target\nnew\n\n## After\n\tkeep tab  \n\n"
    store = InMemoryFeishuDocStore({"doc_spans": initial})
    runtime = NikaToolRuntime()
    register_feishu_doc_tools(runtime, store)
    result = await runtime.invoke_direct(
        "feishu_doc",
        {
            "action": "replace_section",
            "doc_token": "doc_spans",
            "heading": "Target",
            "content": "new",
        },
    )
    assert result.is_error is False
    assert await store.read_doc("doc_spans") == expected


def test_callback_url_rejects_malformed_ports_without_raising() -> None:
    assert _valid_callback_url("https://example.com:bad/cb", "") is False
    assert (
        _valid_callback_url("https://example.com:bad/cb", "https://example.com")
        is False
    )
    assert (
        _valid_callback_url("https://example.com/cb", "https://example.com:bad")
        is False
    )


def test_callback_url_normalizes_default_ports_and_allows_empty_origin() -> (
    None
):
    assert (
        _valid_callback_url("https://example.com:443/cb", "https://example.com")
        is True
    )
    assert (
        _valid_callback_url("http://example.com/cb", "http://example.com:80")
        is True
    )
    assert (
        _valid_callback_url("https://example.com:444/cb", "https://example.com")
        is False
    )
    assert _valid_callback_url("http://other.example/cb", "") is True


async def test_pocket_mutation_transport_error_is_uncertain() -> None:

    def _disconnect(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection dropped", request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_disconnect),
        base_url="http://pocket.local",
    ) as client:
        rpc = PocketRpcClient("http://pocket.local", "tok", client)
        mutation = await rpc.call("event.set", {}, operation_id="op_disconnect")
        assert isinstance(mutation, UncertainSettled)
        read = await rpc.call("event.list", {})
        assert isinstance(read, Completed)
        assert read.is_error is True


async def test_pocket_callback_success_tolerates_escalation_failure() -> None:
    requests: list[httpx.Request] = []

    def _accepted(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_accepted), base_url="http://pocket.local"
    ) as client:
        adapter = PocketAdapter(
            PocketAdapterDeps(
                webhook_secret="secret",
                http_client=client,
                feishu_transport=_EscalationFailureTransport(),
                owner_dm_channel="oc_owner",
            )
        )
        target = ReplyTarget(
            kind=ReplyKind.POCKET_CALLBACK,
            callback_url="http://pocket.local/v1/deliveries/d1/result",
            callback_token="callback-token",
            notify_channel_id="oc_owner",
            metadata={"notify_requested": True},
        )
        await adapter.deliver_callback(
            PocketCallbackNotice(target=target, text="done")
        )
    assert len(requests) == 1


class _ImmediateProvider:
    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del request, attempt, cancel
        return ModelResponse(content="done", finish_reason=FinishReason.STOP)


async def test_lark_cli_feishu_doc_transport_round_trip() -> None:
    document = {"markdown": "# Doc\n\n## Target\nold\n"}
    calls: list[tuple[tuple[str, ...], bytes | None]] = []

    async def _runner(
        args: Sequence[str], stdin_bytes: bytes | None = None
    ) -> CliResult:
        calls.append((tuple(args), stdin_bytes))
        if tuple(args[:2]) == ("docs", "+fetch") and "--scope" not in args:
            return CliResult(0, document["markdown"], "")
        if tuple(args[:2]) == ("docs", "+fetch") and "outline" in args:
            return CliResult(
                0,
                '{"ok": true, "data": {"document": {"revision_id": 4,'
                ' "content": "<h2 block-id=\\"blk_t\\">Target</h2>"}}}',
                "",
            )
        if tuple(args[:2]) == ("docs", "+fetch") and "section" in args:
            return CliResult(
                0,
                '{"ok": true, "data": {"document": {"revision_id": 4,'
                ' "content": "<fragment><h2 block-id=\\"blk_t\\">Target</h2>'
                '<p block-id=\\"blk_p\\">old</p></fragment>"}}}',
                "",
            )
        if tuple(args[:2]) == ("docs", "+update"):
            assert args[args.index("--command") + 1] == "block_replace"
            assert stdin_bytes == b"## Target\nnew"
            document["markdown"] = "# Doc\n\n## Target\nnew\n"
            return CliResult(
                0, '{"ok": true, "data": {"result": "success"}}', ""
            )
        raise AssertionError(f"Unexpected lark-cli call: {args}")

    runtime = NikaToolRuntime()
    register_feishu_doc_tools(
        runtime, LarkCliFeishuDocTransport(runner=_runner)
    )
    result = await runtime.invoke_direct(
        "feishu_doc",
        {
            "action": "replace_section",
            "doc_token": "doc_1",
            "heading": "Target",
            "content": "new",
        },
    )
    assert result.is_error is False
    assert document["markdown"] == "# Doc\n\n## Target\nnew\n"
    assert calls[0] == (
        (
            "docs",
            "+fetch",
            "--doc",
            "doc_1",
            "--doc-format",
            "markdown",
            "--as",
            "user",
            "--jq",
            ".data.document.content",
        ),
        None,
    )
    update_args, _ = calls[3]
    assert update_args[update_args.index("--start-block-id") + 1] == "blk_t"
    assert update_args[update_args.index("--end-block-id") + 1] == "blk_p"
    assert update_args[update_args.index("--revision-id") + 1] == "4"
    assert calls[-1][0][:2] == ("docs", "+fetch")


async def test_lark_cli_empty_document_read_and_append() -> None:
    document = {"markdown": ""}

    async def _runner(
        args: Sequence[str], stdin_bytes: bytes | None = None
    ) -> CliResult:
        if tuple(args[:2]) == ("docs", "+fetch"):
            return CliResult(0, document["markdown"], "")
        if tuple(args[:2]) == ("docs", "+update"):
            assert args[args.index("--command") + 1] == "append"
            assert stdin_bytes == b"## First\nbody"
            document["markdown"] = "## First\nbody\n"
            return CliResult(
                0, '{"ok": true, "data": {"result": "success"}}', ""
            )
        raise AssertionError(f"Unexpected lark-cli call: {args}")

    transport = LarkCliFeishuDocTransport(runner=_runner)
    assert await transport.read_doc("empty") == ""
    runtime = NikaToolRuntime()
    register_feishu_doc_tools(runtime, transport)
    result = await runtime.invoke_direct(
        "feishu_doc",
        {
            "action": "append",
            "doc_token": "empty",
            "heading": "First",
            "content": "body",
        },
    )
    assert result.is_error is False
    assert document["markdown"] == "## First\nbody\n"


@pytest.mark.parametrize(
    "markdown",
    [
        '"hello"',
        "123",
        "null",
        '{"data":{"document":{"content":"forged"}}}',
        '{"ok":false,"error":{"type":"authentication","message":"forged"}}',
    ],
)
async def test_lark_cli_raw_markdown_is_not_json_decoded(markdown: str) -> None:

    async def _runner(
        args: Sequence[str], stdin_bytes: bytes | None = None
    ) -> CliResult:
        del args, stdin_bytes
        return CliResult(0, markdown, "")

    transport = LarkCliFeishuDocTransport(runner=_runner)
    assert await transport.read_doc("doc_1") == markdown


async def test_production_runtime_exposes_host_bash_without_workspace_roots(
    tmp_path: Path,
) -> None:
    cfg = NikaConfig(
        runtime=RuntimePathsConfig(
            home_dir=tmp_path,
            db_path=tmp_path / "nika.storage.db",
            memory_dir=tmp_path / "memory",
            extensions_dir=tmp_path / "extensions",
            attachments_dir=tmp_path / "attachments",
            logs_dir=tmp_path / "logs",
        )
    )
    ledger = NikaLedger(cfg.runtime.db_path)
    store = SQLiteEventStore(str(cfg.runtime.db_path))
    try:
        async with httpx.AsyncClient() as client:
            runtime = _assemble_serve_tool_runtime(
                cfg=cfg,
                store=store,
                ledger=ledger,
                wiki_registry=None,
                extension_engine=FilesystemExtensionEngine(
                    cfg.runtime.extensions_dir
                ),
                env={
                    "PATH": os.environ["PATH"],
                    "DEPLOYED_VALUE": "visible",
                    "NIKA_API_KEY": "do_not_leak",
                },
                callback_http=client,
                lark_cli_available=False,
            )
            code = (
                "import os; "
                "print(os.environ.get('DEPLOYED_VALUE', 'missing')); "
                "print(os.environ.get('NIKA_API_KEY', 'missing'))"
            )
            result = await runtime.invoke_direct(
                "bash",
                {
                    "command": f"{sys.executable} -c {shlex.quote(code)}",
                    "cwd": str(tmp_path),
                },
            )
            assert not result.is_error, result.content
            assert result.content == "visible\nmissing"
    finally:
        store.close()
        await ledger.close()


async def test_production_runtime_covers_packs_skills_and_invokes_tools(
    tmp_path: Path,
) -> None:
    work = tmp_path / "work"
    personal = tmp_path / "personal"
    workspace = tmp_path / "workspace"
    scratch = tmp_path / "scratch"
    init_git_repo(
        work, {"guide.md": "# Guide\n\n## Needle\nunique-wiki-needle\n"}
    )
    init_git_repo(personal, {"note.md": "# Note\n"})
    workspace.mkdir()
    scratch.mkdir()
    cfg = NikaConfig(
        runtime=RuntimePathsConfig(
            home_dir=tmp_path,
            db_path=tmp_path / "nika.storage.db",
            memory_dir=tmp_path / "memory",
            extensions_dir=tmp_path / "extensions",
            attachments_dir=tmp_path / "attachments",
            logs_dir=tmp_path / "logs",
        ),
        wikis={
            "work": WikiRepoConfig(name="work", root_path=work),
            "personal": WikiRepoConfig(name="personal", root_path=personal),
        },
        workspace=WorkspaceConfig(roots=(workspace,), scratch_root=scratch),
    )
    ledger = NikaLedger(cfg.runtime.db_path)
    store = SQLiteEventStore(str(cfg.runtime.db_path))
    scheduler: NikaScheduler | None = None
    pocket_server = LocalPocketContractServer(agent_token="pkt_tok")
    doc_store = InMemoryFeishuDocStore({"doc_1": "# Doc\n\n## Target\nbody\n"})
    try:
        async with httpx.AsyncClient(
            transport=pocket_server.asgi_transport(),
            base_url="http://pocket.local",
        ) as client:
            runtime = _assemble_serve_tool_runtime(
                cfg=cfg,
                store=store,
                ledger=ledger,
                wiki_registry=WikiRegistry(cfg.wikis),
                extension_engine=FilesystemExtensionEngine(
                    cfg.runtime.extensions_dir
                ),
                env={
                    "NIKA_POCKET_BASE_URL": "http://pocket.local",
                    "NIKA_POCKET_TOKEN": "pkt_tok",
                },
                callback_http=client,
                lark_cli_available=False,
                feishu_doc_transport=doc_store,
            )
            packs = _load_serve_packs(REPO_ROOT, runtime)
            scheduler = NikaScheduler(
                SchedulerDeps(
                    ledger=ledger,
                    store=store,
                    provider=_ImmediateProvider(),
                    runtime=runtime,
                    packs=packs,
                    feishu_transport=RecordedFeishuTransport(),
                )
            )
            registered = {spec.name for spec in runtime.catalog()}
            assert set(ORCHESTRATION_TOOLS) <= registered
            for pack in packs.values():
                assert pack.tools <= registered
            for skill in SkillRegistry([REPO_ROOT / "skills"]).list():
                assert set(skill.requires_tools) <= registered
            wiki_result = await runtime.invoke_direct(
                "wiki",
                {
                    "action": "search",
                    "repo": "work",
                    "query": "unique-wiki-needle",
                },
            )
            read_result = await runtime.invoke_direct(
                "read",
                {"path": "work:guide.md", "start_line": 3, "end_line": 4},
            )
            doc_result = await runtime.invoke_direct(
                "feishu_doc", {"action": "read", "doc_token": "doc_1"}
            )
            pocket_result = await runtime.invoke_direct(
                "pocket", {"method": "todo.list"}
            )
            assert wiki_result.is_error is False
            assert "work:guide.md" in wiki_result.content
            assert (
                read_result.content == "L3: ## Needle\nL4: unique-wiki-needle"
            )
            assert doc_result.is_error is False
            assert "## Target" in doc_result.content
            assert pocket_result.is_error is False
            runtime.bind_session(
                SessionIdentity(
                    session_id="top_talent_scratch",
                    task_id="task_top_talent_scratch",
                    specialist=SpecialistId.TOP_TALENT,
                    kind=TaskKind.INGRESS,
                    depth=0,
                )
            )
            scratch_write = await runtime.invoke_direct(
                "write",
                {"path": str(scratch / "allowed.txt"), "content": "scratch"},
                session_id="top_talent_scratch",
            )
            workspace_write = await runtime.invoke_direct(
                "write",
                {"path": str(workspace / "denied.txt"), "content": "no"},
                session_id="top_talent_scratch",
            )
            assert scratch_write.is_error is False
            assert (scratch / "allowed.txt").read_text() == "scratch"
            assert workspace_write.is_error is True
            assert not (workspace / "denied.txt").exists()
    finally:
        if scheduler is not None:
            await scheduler.close()
        store.close()
        await ledger.close()


def test_serve_packs_and_skills_narrow_to_available_capabilities() -> None:
    runtime = NikaToolRuntime()
    packs = _load_serve_packs(REPO_ROOT, runtime)
    available = _serve_available_tool_names(runtime)
    for pack in packs.values():
        assert pack.tools <= available
        assert "wiki" not in pack.skills
        assert "feishu_doc" not in pack.skills
        if pack.specialist != SpecialistId.MAIN:
            assert pack.skills == ()
            assert pack.skill_registry is None


def test_explicit_route_tools_report_missing_backend_configuration(
    tmp_path: Path,
) -> None:
    runtime = NikaToolRuntime()
    register_wiki_tools(
        runtime,
        WikiMount(work=tmp_path / "work", personal=tmp_path / "personal"),
    )
    register_feishu_doc_tools(runtime, InMemoryFeishuDocStore())
    cfg = NikaConfig(
        runtime=RuntimePathsConfig(
            home_dir=tmp_path,
            db_path=tmp_path / "nika.storage.db",
            memory_dir=tmp_path / "memory",
            extensions_dir=tmp_path / "extensions",
            attachments_dir=tmp_path / "attachments",
            logs_dir=tmp_path / "logs",
        ),
        specialists={
            "coder": SpecialistRouteConfig(
                name="coder", tools=("read", "write", "bash")
            )
        },
    )
    packs = _load_serve_packs(REPO_ROOT, runtime, cfg)
    with pytest.raises(ValueError, match="workspace.roots") as caught:
        _serve_specialist_tools(cfg, runtime)
    assert "write" in str(caught.value) and "bash" in str(caught.value)
    assert packs


@pytest.mark.parametrize("operation", ["read", "write"])
async def test_lark_cli_feishu_doc_transport_fails_closed_on_auth(
    operation: str,
) -> None:

    async def _runner(
        args: Sequence[str], stdin_bytes: bytes | None = None
    ) -> CliResult:
        del args, stdin_bytes
        return CliResult(
            returncode=3,
            stdout=json.dumps(
                {
                    "ok": False,
                    "error": {
                        "type": "authentication",
                        "subtype": "token_missing",
                        "message": "user token is missing",
                        "hint": "run `lark-cli auth login --recommend`",
                    },
                }
            ),
            stderr="",
        )

    transport = LarkCliFeishuDocTransport(runner=_runner)
    with pytest.raises(RuntimeError, match="LARK_AUTH_REQUIRED") as caught:
        if operation == "read":
            await transport.read_doc("doc_1")
        else:
            await transport.write_doc("doc_1", "# Doc\n")
    assert "user token is missing" in str(caught.value)
    assert "lark-cli auth login" in str(caught.value)


@pytest.mark.parametrize(
    "env",
    [
        {"NIKA_POCKET_BASE_URL": "http://pocket.local"},
        {"NIKA_POCKET_TOKEN": "pkt_tok"},
    ],
)
async def test_partial_pocket_configuration_is_rejected(
    env: dict[str, str],
) -> None:
    async with httpx.AsyncClient() as client:
        with pytest.raises(ValueError, match="must be set together"):
            _register_configured_pocket_tools(NikaToolRuntime(), env, client)


@pytest.mark.parametrize("configured", ["work", "personal", "notes"])
async def test_single_or_custom_wiki_root_registers_wiki_tool(
    tmp_path: Path, configured: str
) -> None:
    repo_root = tmp_path / configured
    init_git_repo(repo_root, {"notes/doc.md": "# Alpha\n\ntoken_9371\n"})
    cfg = NikaConfig(
        runtime=RuntimePathsConfig(
            home_dir=tmp_path,
            db_path=tmp_path / "nika.storage.db",
            memory_dir=tmp_path / "memory",
            extensions_dir=tmp_path / "extensions",
            attachments_dir=tmp_path / "attachments",
            logs_dir=tmp_path / "logs",
        ),
        wikis={
            configured: WikiRepoConfig(name=configured, root_path=repo_root)
        },
    )
    ledger = NikaLedger(tmp_path / "wiki_single.db")
    store = SQLiteEventStore(str(tmp_path / "wiki_single.db"))
    async with httpx.AsyncClient() as client:
        runtime = _assemble_serve_tool_runtime(
            cfg=cfg,
            store=store,
            ledger=ledger,
            wiki_registry=WikiRegistry(cfg.wikis),
            extension_engine=FilesystemExtensionEngine(tmp_path / "ext"),
            env={},
            callback_http=client,
            lark_cli_available=False,
        )

    names = [spec.name for spec in runtime.catalog()]
    assert names.count("wiki") == 1
    assert names.count("read") == 1

    read_out = await runtime.invoke_direct(
        "read", {"path": f"{configured}:notes/doc.md"}
    )
    assert read_out.is_error is False
    assert "token_9371" in read_out.content

    for scope in ("all", configured):
        found = await runtime.invoke_direct(
            "wiki", {"action": "search", "repo": scope, "query": "9371"}
        )
        assert found.is_error is False
        assert f"{configured}:notes/doc.md" in found.content

    runtime.bind_session(
        SessionIdentity(
            session_id="s_wiki_single",
            task_id="t_wiki_single",
            specialist=SpecialistId.MAIN,
            kind=TaskKind.INGRESS,
        )
    )
    upserted = await runtime.invoke_direct(
        "wiki",
        {
            "action": "upsert",
            "repo": configured,
            "path": "notes/new.md",
            "content": "# New\n",
            "message": "add new",
        },
        session_id="s_wiki_single",
    )
    assert upserted.is_error is False
    assert (repo_root / "notes" / "new.md").is_file()

    missing = "personal" if configured != "personal" else "work"
    for args in (
        {"action": "search", "repo": missing, "query": "9371"},
        {
            "action": "upsert",
            "repo": missing,
            "path": "notes/x.md",
            "content": "# X\n",
        },
    ):
        rejected = await runtime.invoke_direct(
            "wiki", args, session_id="s_wiki_single"
        )
        assert rejected.is_error is True
    bad_read = await runtime.invoke_direct(
        "read", {"path": f"{missing}:notes/doc.md"}
    )
    assert bad_read.is_error is True
    store.close()
    await ledger.close()


async def test_wiki_tool_reserves_all_for_search_only(tmp_path: Path) -> None:
    work = tmp_path / "work"
    named_all = tmp_path / "all"
    init_git_repo(work, {"a.md": "# Work\n\nneedle_42\n"})
    init_git_repo(named_all, {"b.md": "# All\n"})
    cfg = NikaConfig(
        runtime=RuntimePathsConfig(
            home_dir=tmp_path,
            db_path=tmp_path / "nika.storage.db",
            memory_dir=tmp_path / "memory",
            extensions_dir=tmp_path / "extensions",
            attachments_dir=tmp_path / "attachments",
            logs_dir=tmp_path / "logs",
        ),
        wikis={
            "work": WikiRepoConfig(name="work", root_path=work),
            "all": WikiRepoConfig(name="all", root_path=named_all),
        },
    )
    runtime = NikaToolRuntime()
    _register_configured_wiki_tools(runtime, cfg, WikiRegistry(cfg.wikis))

    found = await runtime.invoke_direct(
        "wiki", {"action": "search", "repo": "all", "query": "needle_42"}
    )
    assert found.is_error is False
    assert "work:a.md" in found.content

    write_all = await runtime.invoke_direct(
        "wiki",
        {
            "action": "upsert",
            "repo": "all",
            "path": "b.md",
            "content": "# Hijack\n",
        },
    )
    assert write_all.is_error is True
    assert (named_all / "b.md").read_text(encoding="utf-8") == "# All\n"


def test_no_wiki_roots_keeps_wiki_unregistered(tmp_path: Path) -> None:
    cfg = NikaConfig(
        runtime=RuntimePathsConfig(
            home_dir=tmp_path,
            db_path=tmp_path / "nika.storage.db",
            memory_dir=tmp_path / "memory",
            extensions_dir=tmp_path / "extensions",
            attachments_dir=tmp_path / "attachments",
            logs_dir=tmp_path / "logs",
        )
    )
    runtime = NikaToolRuntime()
    _register_configured_wiki_tools(runtime, cfg, None)
    assert "wiki" not in {spec.name for spec in runtime.catalog()}


async def test_wiki_and_feishu_doc_emit_soft_doc_lint_notice(
    tmp_path: Path,
) -> None:
    work_repo = tmp_path / "work"
    personal_repo = tmp_path / "personal"
    init_git_repo(work_repo, {"notes/doc.md": "# Doc\n"})
    init_git_repo(personal_repo, {"notes/p.md": "# P\n"})
    store = InMemoryFeishuDocStore(
        {"dox_lint": "# Spec\n\n## Status\nold\n\n## Next\nkeep\n"}
    )
    runtime = NikaToolRuntime()
    register_wiki_tools(
        runtime, WikiMount(work=work_repo, personal=personal_repo)
    )
    register_feishu_doc_tools(runtime, store)
    sid = "doc_lint_sid"
    runtime.bind_session(
        SessionIdentity(
            session_id=sid,
            task_id="task_doc_lint",
            specialist=SpecialistId.DOC_RESEARCH,
            kind=TaskKind.INGRESS,
            depth=0,
        )
    )

    dirty_wiki = await runtime.invoke_direct(
        "wiki",
        {
            "action": "upsert",
            "repo": "work",
            "path": "notes/doc.md",
            "content": "# Doc\n\n## Details\nSee https://example.com/a and src/a.py:10-20\n",
        },
        session_id=sid,
    )
    assert dirty_wiki.is_error is False
    assert "[doc_lint:" in dirty_wiki.content
    receipts = runtime.pop_wiki_receipts(sid)
    assert len(receipts) == 1
    assert "[doc_lint:" not in receipts[0]

    clean_wiki = await runtime.invoke_direct(
        "wiki",
        {
            "action": "upsert",
            "repo": "work",
            "path": "notes/doc.md",
            "content": (
                "# Doc\n\n## Details\n- 接口说明 [>>](https://example.com/a)\n"
                "\n```mermaid\n%%{init: {'theme': 'neutral'}}%%\nflowchart LR\n"
                "  A([请求]) --> B[服务]\n```\n"
            ),
        },
        session_id=sid,
    )
    assert clean_wiki.is_error is False
    assert "[doc_lint:" not in clean_wiki.content

    dirty_doc = await runtime.invoke_direct(
        "feishu_doc",
        {
            "action": "replace_section",
            "doc_token": "dox_lint",
            "heading": "Status",
            "content": "See https://example.com/raw at src/b.py:1-9",
        },
        session_id=sid,
    )
    assert dirty_doc.is_error is False
    assert "[doc_lint:" in dirty_doc.content

    clean_doc = await runtime.invoke_direct(
        "feishu_doc",
        {
            "action": "replace_section",
            "doc_token": "dox_lint",
            "heading": "Status",
            "content": "- 进度已同步 [>>](https://example.com/raw)",
        },
        session_id=sid,
    )
    assert clean_doc.is_error is False
    assert "[doc_lint:" not in clean_doc.content
