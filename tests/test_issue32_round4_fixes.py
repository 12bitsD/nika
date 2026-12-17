"""PR #89 Round-4 regressions: routes persisted on tasks rows across restart, fork, and cleanup."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from nextloop import (
    ApprovalPolicy,
    CandidateRequest,
    Completed,
    ModelResponse,
    SQLiteEventStore,
    ToolCall,
    ToolContext,
    ToolSpec,
)

from nika.contracts import (
    ControlAction,
    ControlActionKind,
    TaskStatus,
)
from nika.core.tools import NikaToolRuntime
from nika.runtime.fork_ops import prepare_fork
from nika.runtime.scheduler import NikaScheduler
from nika.storage.db import NikaLedger
from tests.support import make_scheduler_deps
from tests.test_issue32_round3_fixes import (
    _env,
    _packs,
    _setup_stack,
    _tc,
    _txt,
)


def _reopen_stack(db_path: Path, tmp_path: Path, provider: Any):
    """Simulate a full daemon restart: fresh ledger connection, store, runtime, scheduler."""
    from nika.config import DeviceLinkConfig
    from nika.workspace.device_link import DeviceLinkRunner
    from nika.workspace.workspace import (
        WorkspaceMount,
        register_workspace_tools,
    )
    from nika.workspace.worktrees import WorktreeManager
    from tests.test_issue32_round3_fixes import _FakeDl

    roots = tmp_path / "roots"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    runtime = NikaToolRuntime()
    dl = _FakeDl()
    runner = DeviceLinkRunner(
        DeviceLinkConfig(
            hub_url="https://hub.example:8443",
            binary="/opt/bin/dl",
            state_dir=tmp_path / "dl-state",
        ),
        env={"PATH": "/usr/bin:/bin", "DL_TOKEN": "tok"},
        run_process=dl,
    )
    register_workspace_tools(
        runtime,
        WorkspaceMount(
            roots=(roots,), scratch_roots=(tmp_path / "scratch",)
        ),
        device_link=runner,
        ledger=ledger,
    )
    wt_manager = WorktreeManager(
        tmp_path / "wt_home", workspace_roots=(roots,)
    )
    runtime.worktree_manager = wt_manager
    runtime.device_link = runner
    deps = make_scheduler_deps(
        type("S", (), {"ledger": ledger, "store": store})(),  # type: ignore[arg-type]
        provider,
        runtime,
        packs=_packs(("probe_env",)),
    )
    deps.worktrees = wt_manager
    deps.memory_dir = tmp_path / "memory"
    sched = NikaScheduler(deps)

    async def _probe_env(args: dict[str, Any], ctx: ToolContext) -> Any:
        del args
        await runtime.execute(
            ToolCall("inner_pwd", "bash", json.dumps({"command": "pwd"})),
            {"command": "pwd"},
            session_id=ctx.session_id,
            turn=ctx.turn,
            step=ctx.step,
            cancel=ctx.cancel,
        )
        return Completed("probed", concludes_turn=False)

    runtime.register(
        ToolSpec(
            name="probe_env",
            description="probe environment after approval",
            parameters={"type": "object", "properties": {}},
            approval=ApprovalPolicy(version="v1"),
        ),
        _probe_env,
    )
    return ledger, store, runtime, sched, dl


async def test_r4_waiting_approval_route_survives_full_restart(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "r3.db"
    tk = "web:r4_restart_nd"
    probed = asyncio.Event()

    class _P1:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            tools = [m for m in request.messages if m.role == "tool"]
            if not tools:
                return _tc("p1", "probe_env", {})
            return _txt("done")

    st1, _rt1, sched1, _dl1, _roots = _setup_stack(
        tmp_path, _P1(), extra_main=("probe_env",)
    )
    rt1 = sched1._deps.runtime

    async def _probe1(args: dict[str, Any], ctx: ToolContext) -> Any:
        del args, ctx
        return Completed("probed", concludes_turn=False)

    rt1.register(
        ToolSpec(
            name="probe_env",
            description="probe",
            parameters={"type": "object", "properties": {}},
            approval=ApprovalPolicy(version="v1"),
        ),
        _probe1,
    )
    t1_id = ""
    try:
        await st1.ledger.set_thread_workspace(tk, "alpha")
        await st1.ledger.set_thread_device(tk, "node1")
        r1 = await sched1._ingest(
            _env("e1", tk, "approval restart", workspace="alpha", device="node1"),
            grant_scope=None,
        )
        t1_id = r1.task_id
        await asyncio.wait_for(sched1.drain(), timeout=3)
        for _ in range(300):
            t = await st1.ledger.get_task(t1_id)
            if t is not None and t.status == TaskStatus.NEED_DECISION:
                break
            await asyncio.sleep(0.005)
        # Selector flips to beta+local while waiting, then daemon restarts.
        await st1.ledger.set_thread_workspace(tk, "beta")
        await st1.ledger.set_thread_device(tk, "local")
    finally:
        await sched1.close()
        await st1.close()
    st1.store.close()

    class _P2:
        def __init__(self) -> None:
            self.users: list[str] = []

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            self.users.extend(
                str(m.content or "")
                for m in request.messages
                if m.role == "user"
            )
            return _txt("resumed after restart")

    p2 = _P2()
    ledger2, store2, _runtime2, sched2, dl2 = _reopen_stack(
        db_path, tmp_path, p2
    )
    orig_exec = sched2._deps.runtime.execute

    async def _spy_exec(call: Any, arguments: Any, **kw: Any) -> Any:
        if call.name == "bash":
            probed.set()
        return await orig_exec(call, arguments, **kw)

    sched2._deps.runtime.execute = _spy_exec  # type: ignore[method-assign]
    try:
        await sched2.recover()
        decided = await sched2.apply_control(
            ControlAction(
                event_id="ctl_r4_approve",
                thread_key=tk,
                action=ControlActionKind.DECIDE,
                decision="approve",
                target=t1_id,
                source="web",
            )
        )
        assert decided.get("ok") is True, decided
        resume_id = str(decided["task_id"])
        await asyncio.wait_for(probed.wait(), timeout=5)
        await asyncio.wait_for(sched2.drain(), timeout=5)
        row = await ledger2.get_task(resume_id)
        assert row is not None
        assert row.workspace == "alpha" and row.device == "node1"
        assert any("exec" in c and "node1" in c for c in dl2.calls), dl2.calls
    finally:
        await sched2.close()
        await ledger2.close()
        store2.close()


async def test_r4_queued_route_survives_full_restart(tmp_path: Path) -> None:
    db_path = tmp_path / "r3.db"
    tk = "web:r4_restart_q"
    t1_entered = asyncio.Event()
    release_t1 = asyncio.Event()

    class _P1:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            t1_entered.set()
            await release_t1.wait()
            return _txt("first done")

    st1, _rt1, sched1, _dl1, _roots = _setup_stack(tmp_path, _P1())
    q_id = ""
    t1_id = ""
    try:
        await st1.ledger.set_thread_workspace(tk, "alpha")
        await st1.ledger.set_thread_device(tk, "node1")
        r1 = await sched1._ingest(
            _env("e1", tk, "blocking turn", workspace="alpha", device="node1"),
            grant_scope=None,
        )
        t1_id = r1.task_id
        await asyncio.wait_for(t1_entered.wait(), timeout=2)
        r2 = await sched1._ingest(
            _env(
                "e2",
                tk,
                "queued alpha turn",
                workspace="alpha",
                device="node1",
                send_mode="queue",
            ),
            grant_scope=None,
        )
        q_id = r2.task_id
        await st1.ledger.set_thread_workspace(tk, "beta")
        await st1.ledger.set_thread_device(tk, "local")
    finally:
        release_t1.set()
        await sched1.close()
        # Simulate crash of only the in-flight turn, leaving T2 queued.
        await st1.ledger.set_task_status(
            t1_id, TaskStatus.INTERRUPTED, stop_reason="crash"
        )
        await st1.close()
    st1.store.close()

    class _P2:
        def __init__(self) -> None:
            self.users: list[str] = []

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            self.users.extend(
                str(m.content or "")
                for m in request.messages
                if m.role == "user"
            )
            tools = [m for m in request.messages if m.role == "tool"]
            if not tools:
                return _tc("q1", "bash", {"command": "pwd"})
            return _txt("queued done")

    p2 = _P2()
    ledger2, store2, _runtime2, sched2, dl2 = _reopen_stack(
        db_path, tmp_path, p2
    )
    try:
        await sched2.recover()
        for _ in range(400):
            row = await ledger2.get_task(q_id)
            if row is not None and row.status == TaskStatus.DONE:
                break
            await asyncio.sleep(0.01)
        await asyncio.wait_for(sched2.drain(), timeout=5)
        row = await ledger2.get_task(q_id)
        assert row is not None and row.status == TaskStatus.DONE
        assert row.workspace == "alpha" and row.device == "node1"
        assert any("exec" in c and "node1" in c for c in dl2.calls), dl2.calls
        joined = "\n".join(p2.users)
        assert "workspace=alpha" in joined and "device=node1" in joined
    finally:
        await sched2.close()
        await ledger2.close()
        store2.close()


async def test_r4_fork_uses_anchor_task_route(tmp_path: Path) -> None:
    db_path = tmp_path / "r3.db"
    tk = "web:r4_fork"

    class _P:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            return _txt("done")

    st1, _rt1, sched1, _dl1, _roots = _setup_stack(tmp_path, _P())
    try:
        await st1.ledger.set_thread_workspace(tk, "alpha")
        await st1.ledger.set_thread_device(tk, "node1")
        r1 = await sched1._ingest(
            _env("e1", tk, "anchor turn", workspace="alpha", device="node1"),
            grant_scope=None,
        )
        await asyncio.wait_for(sched1.drain(), timeout=3)
        await st1.ledger.set_thread_workspace(tk, "beta")
        await st1.ledger.set_thread_device(tk, "local")
        plan = prepare_fork(db_path, tk, anchor_task_id=r1.task_id)
        assert plan.workspace == "alpha", plan.workspace
        assert plan.device == "node1", plan.device
    finally:
        await sched1.close()
        await st1.close()


async def test_r4_superseded_decision_and_archive_clear_runtime_routes(
    tmp_path: Path,
) -> None:
    tk = "web:r4_cleanup"

    class _P:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            tools = [m for m in request.messages if m.role == "tool"]
            if not tools:
                return _tc("p1", "probe_env", {})
            return _txt("done")

    st1, rt1, sched1, _dl1, _roots = _setup_stack(
        tmp_path, _P(), extra_main=("probe_env",)
    )

    async def _probe(args: dict[str, Any], ctx: ToolContext) -> Any:
        del args, ctx
        return Completed("probed", concludes_turn=False)

    rt1.register(
        ToolSpec(
            name="probe_env",
            description="probe",
            parameters={"type": "object", "properties": {}},
            approval=ApprovalPolicy(version="v1"),
        ),
        _probe,
    )
    release = asyncio.Event()

    class _HoldP:
        def __init__(self) -> None:
            self.calls = 0

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            self.calls += 1
            await release.wait()
            return _txt("new msg done")

    try:
        await st1.ledger.set_thread_workspace(tk, "alpha")
        await st1.ledger.set_thread_device(tk, "node1")
        r1 = await sched1._ingest(
            _env("e1", tk, "approval cleanup", workspace="alpha", device="node1"),
            grant_scope=None,
        )
        await asyncio.wait_for(sched1.drain(), timeout=3)
        for _ in range(300):
            t = await st1.ledger.get_task(r1.task_id)
            if t is not None and t.status == TaskStatus.NEED_DECISION:
                break
            await asyncio.sleep(0.005)
        assert r1.task_id in rt1._task_routes

        sched1._deps.provider = _HoldP()  # type: ignore[attr-defined]
        r2 = await sched1._ingest(
            _env("e2", tk, "replace approval", workspace="alpha", device="node1"),
            grant_scope=None,
        )
        assert r1.task_id not in rt1._task_routes
        for _ in range(200):
            if sched1._deps.provider.calls > 0:  # type: ignore[attr-defined]
                break
            await asyncio.sleep(0.005)
        assert r2.task_id in rt1._task_routes

        arch = await sched1.apply_control(
            ControlAction(
                event_id="ctl_r4_arch",
                thread_key=tk,
                action=ControlActionKind.ARCHIVE,
                source="web",
            )
        )
        assert arch.get("ok") is True
        assert r2.task_id not in rt1._task_routes
    finally:
        release.set()
        await sched1.close()
        await st1.close()
