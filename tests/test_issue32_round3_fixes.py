"""PR #89 Round-3 regressions: route snapshot lifecycle across steer/queue, children, and approval resume."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from nextloop import (
    ApprovalPolicy,
    CandidateRequest,
    Completed,
    FinishReason,
    LoopConfig,
    ModelResponse,
    ToolCall,
    ToolContext,
    ToolSpec,
)

from nika.config import DeviceLinkConfig
from nika.contracts import (
    ControlAction,
    ControlActionKind,
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    SpecialistId,
    TaskStatus,
)
from nika.core.tools import NikaToolRuntime
from nika.proc import BoundedProcessResult
from nika.runtime.scheduler import NikaScheduler
from nika.skills.packs import SpecialistPack
from nika.workspace.device_link import DeviceLinkRunner
from nika.workspace.workspace import WorkspaceMount, register_workspace_tools
from tests.support import build_ledger_store, make_scheduler_deps


def _tc(call_id: str, name: str, args: dict[str, Any]) -> ModelResponse:
    return ModelResponse(
        content="",
        tool_calls=(
            ToolCall(
                call_id,
                name,
                json.dumps(args),
                operation_id=f"op_{call_id}",
            ),
        ),
        finish_reason=FinishReason.TOOL_CALLS,
    )


def _txt(text: str) -> ModelResponse:
    return ModelResponse(
        content=text,
        tool_calls=(),
        finish_reason=FinishReason.STOP,
    )


def _env(
    event_id: str,
    tk: str,
    prompt: str,
    *,
    workspace: str | None = None,
    device: str | None = None,
    send_mode: str = "steer",
) -> IngressEnvelope:
    return IngressEnvelope(
        event_id=event_id,
        source="web",
        thread_key=tk,
        prompt=prompt,
        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        requested_workspace=workspace,
        requested_device=device,
        send_mode=send_mode,  # type: ignore[arg-type]
    )


def _packs(extra_main: tuple[str, ...] = ()) -> dict[SpecialistId, SpecialistPack]:
    common = frozenset({"bash", "read", "grep", "write", "edit", "report_task"})
    tools_by_spec = {
        SpecialistId.MAIN: common
        | {"message_peer", "consult_peer", "dispatch_task"}
        | frozenset(extra_main),
        SpecialistId.CODER: common | {"consult_peer", "message_peer"},
        SpecialistId.EVAL: frozenset({"bash", "read", "grep", "report_task"}),
    }
    return {
        spec: SpecialistPack(
            specialist=spec,
            tools=tools_by_spec[spec],
            skills=(),
            loop_config=LoopConfig(
                system_prompt=str(spec), max_pending_inputs=1
            ),
        )
        for spec in (
            SpecialistId.MAIN,
            SpecialistId.CODER,
            SpecialistId.EVAL,
        )
    }


class _FakeDl:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    async def __call__(
        self,
        argv: Any,
        *,
        env: Any,
        max_seconds: float,
        cancel: Any = None,
        max_output_bytes: int = 1024,
    ) -> BoundedProcessResult:
        del env, max_seconds, cancel, max_output_bytes
        args = tuple(str(a) for a in argv)
        self.calls.append(args)
        return BoundedProcessResult(0, "remote-ok\n", "")


def _setup_stack(
    tmp_path: Path, provider: Any, *, extra_main: tuple[str, ...] = ()
):
    from nika.workspace.worktrees import WorktreeManager

    roots = tmp_path / "roots"
    for label in ("alpha", "beta"):
        (roots / label / ".git").mkdir(parents=True)
    storage = build_ledger_store(tmp_path / "r3.db")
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
        ledger=storage.ledger,
    )
    wt_home = tmp_path / "wt_home"
    wt_home.mkdir(parents=True, exist_ok=True)
    wt_manager = WorktreeManager(wt_home, workspace_roots=(roots,))
    runtime.worktree_manager = wt_manager
    runtime.device_link = runner
    deps = make_scheduler_deps(
        storage, provider, runtime, packs=_packs(extra_main)
    )
    deps.worktrees = wt_manager
    mem_dir = tmp_path / "memory"
    mem_dir.mkdir(parents=True, exist_ok=True)
    deps.memory_dir = mem_dir
    sched = NikaScheduler(deps)
    return storage, runtime, sched, dl, roots


async def _wait_until(pred: Any, *, max_seconds: float = 3.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_seconds
    while not pred():
        if loop.time() > deadline:
            raise AssertionError("timed out waiting for condition")
        await asyncio.sleep(0.005)


async def test_steer_queue_full_fallback_preserves_requested_route(
    tmp_path: Path,
) -> None:
    """Steer that cannot enter the running loop queues a followup that must keep its requested route."""
    tk = "web:r3_steer"
    t1_entered = asyncio.Event()
    release_t1 = asyncio.Event()
    followup_prompts: list[str] = []

    class _Provider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            users = [
                str(m.content or "")
                for m in request.messages
                if m.role == "user"
            ]
            tools = [
                str(m.content or "")
                for m in request.messages
                if m.role == "tool"
            ]
            last = users[-1] if users else ""
            if tools:
                return _txt("done")
            if "first blocking turn" in last and not t1_entered.is_set():
                t1_entered.set()
                await release_t1.wait()
                return _txt("first done")
            if "steer filler" in last:
                return _txt("filler done")
            if "followup alpha turn" in last:
                followup_prompts.append("\n".join(users))
                return _tc("c1", "bash", {"command": "pwd"})
            return _tc("c2", "bash", {"command": "pwd"})

    storage, runtime, sched, dl, roots = _setup_stack(
        tmp_path, _Provider()
    )
    alpha = str((roots / "alpha").resolve())
    try:
        await storage.ledger.set_thread_workspace(tk, "alpha")
        await storage.ledger.set_thread_device(tk, "node1")
        r1 = await sched._ingest(
            _env("e1", tk, "first blocking turn", workspace="alpha", device="node1"),
            grant_scope=None,
        )
        await asyncio.wait_for(t1_entered.wait(), timeout=2)

        # Fill the single-slot steer inbox so the next steer falls back to queue.
        fill = await sched._ingest(
            _env("e_fill", tk, "steer filler", workspace="alpha", device="node1"),
            grant_scope=None,
        )
        assert fill.steered is True

        # User keeps alpha+node1 for this followup; inbox is full -> queued followup.
        r2 = await sched._ingest(
            _env(
                "e2",
                tk,
                "followup alpha turn",
                workspace="alpha",
                device="node1",
            ),
            grant_scope=None,
        )
        assert r2.steered is False

        # Another queued message (or selector switch) rewrites threads to beta+local before T2 starts.
        await storage.ledger.set_thread_workspace(tk, "beta")
        await storage.ledger.set_thread_device(tk, "local")
        r3 = await sched._ingest(
            _env(
                "e3",
                tk,
                "queued beta turn",
                workspace="beta",
                device="local",
                send_mode="queue",
            ),
            grant_scope=None,
        )
        assert r3.steered is False

        release_t1.set()
        await asyncio.wait_for(sched.drain(), timeout=5)

        assert followup_prompts, "followup turn did not run"
        assert "workspace=alpha" in followup_prompts[0]
        assert "device=node1" in followup_prompts[0]
        await _wait_until(lambda: len(dl.calls) >= 1)
        assert any("exec" in c and "node1" in c and "pwd" in c for c in dl.calls), (dl.calls, alpha)
        t1 = await storage.ledger.get_task(r1.task_id)
        t2 = await storage.ledger.get_task(r2.task_id)
        t3 = await storage.ledger.get_task(r3.task_id)
        assert t1 is not None and t1.status == TaskStatus.DONE
        assert t2 is not None and t2.status == TaskStatus.DONE
        assert t3 is not None and t3.status == TaskStatus.DONE
    finally:
        release_t1.set()
        await sched.close()
        await storage.close()


async def test_children_and_turn_prompt_share_pinned_parent_route(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Switching selector mid-turn must not split parent prompt/worktree from tools or reroute children."""
    tk = "web:r3_children"
    t1_entered = asyncio.Event()
    release_t1 = asyncio.Event()
    recorded_users: dict[str, list[str]] = {"main": [], "coder": [], "eval": []}
    worktree_threads: list[tuple[str, str]] = []

    class _Provider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            sys_p = str(request.messages[0].content or "")
            role = "coder" if "coder" in sys_p else "eval" if "eval" in sys_p else "main"
            users = [
                str(m.content or "")
                for m in request.messages
                if m.role == "user"
            ]
            tools = [
                str(m.content or "")
                for m in request.messages
                if m.role == "tool"
            ]
            recorded_users[role].append("\n".join(users))
            if role == "main":
                if not tools:
                    t1_entered.set()
                    await release_t1.wait()
                    return _tc(
                        "m1",
                        "message_peer",
                        {
                            "specialist": "coder",
                            "message": "check env in child",
                            "wait": False,
                        },
                    )
                if len(tools) == 1:
                    return _tc(
                        "m2",
                        "consult_peer",
                        {
                            "specialist": "eval",
                            "artifact": "plan",
                            "question": "check env in consult",
                        },
                    )
                return _txt("main done")
            if role == "eval":
                return _txt("eval blind review ok")
            if not tools:
                return _tc("k1", "bash", {"command": "pwd"})
            return _tc(
                "k2", "report_task", {"status": "done", "summary": "coder done"}
            )

    storage, runtime, sched, dl, roots = _setup_stack(
        tmp_path, _Provider()
    )
    alpha = str((roots / "alpha").resolve())
    ledger = storage.ledger

    # Observe torn writes: if workspace and device are written in two transactions,
    # reading the thread inside set_thread_device sees the old device.
    torn_writes: list[tuple[str | None, str | None]] = []
    orig_get_thread = ledger.get_thread
    orig_set_dev = ledger.set_thread_device

    async def _spy_set_dev(thread_key: str, device: str | None) -> None:
        snap = await orig_get_thread(thread_key)
        if snap is not None:
            torn_writes.append((snap.workspace, snap.device))
        await orig_set_dev(thread_key, device)

    monkeypatch.setattr(ledger, "set_thread_device", _spy_set_dev)

    # Simulate a concurrent selector flip right after the task binds its route:
    # every get_thread AFTER the bind-time read reports beta+local.
    thread_reads = {"n": 0}

    async def _flipping_get_thread(thread_key: str):
        snap = await orig_get_thread(thread_key)
        if thread_key == tk and snap is not None:
            thread_reads["n"] += 1
            if thread_reads["n"] >= 2:
                from dataclasses import replace

                return replace(snap, workspace="beta", device="local")
        return snap

    monkeypatch.setattr(ledger, "get_thread", _flipping_get_thread)

    orig_ensure = runtime.worktree_manager.ensure_for_turn

    async def _spy_ensure(task: Any, thread: Any) -> None:
        worktree_threads.append((str(task.specialist), thread.workspace or ""))
        await orig_ensure(task, thread)

    monkeypatch.setattr(sched._deps.worktrees, "ensure_for_turn", _spy_ensure)

    try:
        await ledger.set_thread_workspace(tk, "alpha")
        await ledger.set_thread_device(tk, "node1")
        torn_writes.clear()
        res = await sched._ingest(
            _env("e1", tk, "main turn", workspace="alpha", device="node1"),
            grant_scope=None,
        )
        await asyncio.wait_for(t1_entered.wait(), timeout=2)
        # Selector changed while the main model call is in flight.
        await orig_set_dev(tk, "local")
        release_t1.set()
        await asyncio.wait_for(sched.drain(), timeout=5)

        tasks = await ledger.list_tasks_for_thread(tk)
        children = [t for t in tasks if t.task_id != res.task_id]
        await _wait_until(
            lambda: all(t.status == TaskStatus.DONE for t in children)
            and len(children) >= 2
        )

        assert torn_writes == [], (
            "set_thread_device should not be called separately from workspace writeback: "
            f"{torn_writes}"
        )
        assert ("coder", "alpha") in worktree_threads
        assert recorded_users["main"] and "workspace=alpha" in recorded_users["main"][0]
        assert "device=node1" in recorded_users["main"][0]

        coder_prompt = "\n".join(recorded_users["coder"])
        eval_prompt = "\n".join(recorded_users["eval"])
        assert "workspace=alpha" in coder_prompt
        assert "device=node1" in coder_prompt
        assert "workspace=alpha" in eval_prompt
        assert "device=node1" in eval_prompt
        assert any("exec" in c and "node1" in c and "pwd" in c for c in dl.calls), (dl.calls, alpha)
        consult_tasks = [t for t in children if t.kind.value == "consult"]
        assert consult_tasks
        for ct in consult_tasks:
            row = await ledger.get_task(ct.task_id)
            assert row is not None
            assert (row.workspace, row.device) == ("alpha", "node1")
            assert ct.task_id not in runtime._task_routes
    finally:
        release_t1.set()
        await sched.close()
        await storage.close()


async def test_approval_resume_inherits_waiting_task_route(
    tmp_path: Path,
) -> None:
    """Approving a waiting task resumes on the waiting task's pinned route, not the current selector."""
    tk = "web:r3_approval"
    nd_seen = asyncio.Event()
    release_probe = asyncio.Event()
    resume_prompts: list[str] = []

    class _Provider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            users = [
                str(m.content or "")
                for m in request.messages
                if m.role == "user"
            ]
            tools = [
                str(m.content or "")
                for m in request.messages
                if m.role == "tool"
            ]
            if any("Decision from" in u for u in users):
                resume_prompts.append("\n".join(users))
            if not tools:
                return _tc("p1", "probe_env", {})
            return _txt("resumed done")

    storage, runtime, sched, dl, roots = _setup_stack(
        tmp_path, _Provider(), extra_main=("probe_env",)
    )
    alpha = str((roots / "alpha").resolve())
    bound_views: dict[str, tuple[str | None, str | None]] = {}
    orig_bind = sched._bind_task_route_snapshot

    async def _spy_bind(task: Any) -> Any:
        view = await orig_bind(task)
        bound_views[task.task_id] = (view.workspace, view.device)
        return view

    sched._bind_task_route_snapshot = _spy_bind  # type: ignore[method-assign]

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
        release_probe.set()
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

    try:
        await storage.ledger.set_thread_workspace(tk, "alpha")
        await storage.ledger.set_thread_device(tk, "node1")
        r1 = await sched._ingest(
            _env("e1", tk, "need approval turn", workspace="alpha", device="node1"),
            grant_scope=None,
        )
        await asyncio.wait_for(sched.drain(), timeout=3)

        async def _is_nd() -> bool:
            t = await storage.ledger.get_task(r1.task_id)
            if t is not None and t.status == TaskStatus.NEED_DECISION:
                nd_seen.set()
                return True
            return False

        for _ in range(300):
            if await _is_nd():
                break
            await asyncio.sleep(0.005)
        assert nd_seen.is_set()
        waiting = await storage.ledger.get_task(r1.task_id)
        assert waiting is not None
        assert runtime.task_route(waiting.task_id) == ("alpha", "node1")

        # Selector flips while approval is pending.
        await storage.ledger.set_thread_workspace(tk, "beta")
        await storage.ledger.set_thread_device(tk, "local")

        decided = await sched.apply_control(
            ControlAction(
                event_id="ctl_approve_1",
                thread_key=tk,
                action=ControlActionKind.DECIDE,
                decision="approve",
                target=waiting.task_id,
                source="web",
            )
        )
        assert decided.get("ok") is True, decided
        resume_id = str(decided["task_id"])
        await _wait_until(lambda: release_probe.is_set(), max_seconds=5)
        await asyncio.wait_for(sched.drain(), timeout=5)
        for _ in range(300):
            rt = await storage.ledger.get_task(resume_id)
            if rt is not None and rt.status == TaskStatus.DONE:
                break
            await asyncio.sleep(0.005)

        assert any("exec" in c and "node1" in c and "pwd" in c for c in dl.calls), (dl.calls, alpha)
        assert rt is not None
        assert (rt.workspace, rt.device) == ("alpha", "node1")
        assert bound_views.get(resume_id) == ("alpha", "node1")
        assert waiting.task_id not in runtime._task_routes
    finally:
        release_probe.set()
        await sched.close()
        await storage.close()


async def test_active_routes_survive_churn_and_deleted_queue_routes_are_cleaned(
    tmp_path: Path,
) -> None:
    """In-flight routes are never LRU-evicted, and deleting a queued task drops its staged route."""
    tk = "web:r3_churn"
    block = asyncio.Event()
    started = asyncio.Event()

    class _Provider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            users = [
                str(m.content or "")
                for m in request.messages
                if m.role == "user"
            ]
            if any("hold main" in u for u in users):
                started.set()
                await block.wait()
            return _txt("ok")

    storage, runtime, sched, _dl, _roots = _setup_stack(
        tmp_path, _Provider()
    )
    try:
        await storage.ledger.set_thread_workspace(tk, "alpha")
        await storage.ledger.set_thread_device(tk, "node1")
        r1 = await sched._ingest(
            _env("e1", tk, "hold main", workspace="alpha", device="node1"),
            grant_scope=None,
        )
        await asyncio.wait_for(started.wait(), timeout=2)
        r2 = await sched._ingest(
            _env(
                "e2",
                tk,
                "queued to delete",
                workspace="alpha",
                device="node1",
                send_mode="queue",
            ),
            grant_scope=None,
        )
        queued_row = await storage.ledger.get_task(r2.task_id)
        assert queued_row is not None
        assert (queued_row.workspace, queued_row.device) == ("alpha", "node1")

        # 600 other tasks run concurrently while r1 is in flight.
        for i in range(600):
            runtime.bind_task_route(
                f"other_{i}", workspace="beta", device="local"
            )

        assert runtime.task_route(r1.task_id) == ("alpha", "node1")

        deleted = await sched.apply_control(
            ControlAction(
                event_id="ctl_qdel_1",
                thread_key=tk,
                action=ControlActionKind.QUEUE_DELETE,
                target=r2.task_id,
                source="web",
            )
        )
        assert deleted.get("ok") is True, deleted
        assert runtime.task_route(r2.task_id) is None

        block.set()
        await asyncio.wait_for(sched.drain(), timeout=3)
        for i in range(300):
            tid = f"settled_{i}"
            runtime.bind_task_route(tid, workspace="beta", device="local")
            runtime.clear_task_route(tid)
        assert r1.task_id not in runtime._task_routes
        settled_row = await storage.ledger.get_task(r1.task_id)
        assert settled_row is not None
        assert (settled_row.workspace, settled_row.device) == ("alpha", "node1")
    finally:
        block.set()
        await sched.close()
        await storage.close()
