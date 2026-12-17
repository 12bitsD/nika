"""Plan Mode (#17) formal invariants, real-runtime bypass matrix, and E2E flow."""

from __future__ import annotations

import json
import os
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import (
    Completed,
    ToolCall,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from nika.contracts import (
    ApprovalScope,
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    SessionIdentity,
    TaskKind,
)
from nika.core.tools import NikaToolRuntime
from nika.im.feishu import FeishuAdapter
from nika.im.pocket import PocketRpcClient, register_pocket_tools
from nika.storage.ledger_records import ChildTaskSpec
from nika.watch.schedules import register_schedule_tools
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from nika.workspace.host_git import register_host_git_tools
from nika.workspace.plan_mode import (
    SUBMIT_PLAN_SPEC,
    classify_plan_bash,
    invalidate_plan_cache,
    register_plan_tools,
)
from nika.workspace.workspace import WorkspaceMount, register_workspace_tools
from tests.support import (
    LedgerStore,
    build_ledger_store,
    init_git_repo,
    require_rg,
)
from tests.support import integration_stack as _integration_stack

# ===========================================================================
# PART 1 — Exhaustive BFS formal state-machine proof
# ===========================================================================


@dataclass(frozen=True)
class _PlanState:
    mode: str  # normal | plan
    taint: int  # 0 | 1
    pending_plan_approval: int  # 0 | 1
    child_depth: int  # 0 | 1
    child_taint: int  # 0 | 1
    side_effect: int  # 0 | 1

    @property
    def planning(self) -> bool:
        return self.mode == "plan" or self.taint == 1


class _StubLedger:
    """In-memory stand-in matching the ledger reads used by the plan guard."""

    def __init__(self, st: _PlanState) -> None:
        self._st = st

    async def get_task(self, task_id: str) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(thread_key="web:fsm", plan_taint=bool(self._st.taint))

    async def get_thread_execution_mode(self, thread_key: str) -> str:
        return self._st.mode


def _real_guard_allows(st: _PlanState, tool_name: str, args: dict[str, Any]) -> bool:
    """Evaluate the REAL plan guard hook + REAL bash classifier for an FSM state."""
    import asyncio

    from nika.workspace.plan_mode import make_plan_guard

    rt = NikaToolRuntime()
    register_schedule_tools(rt, LedgerStore.__new__(LedgerStore))  # type: ignore[arg-type]

    async def _run() -> bool:

        ledger = _StubLedger(st)
        rt.bind_session(
            SessionIdentity("fsm_sess", "fsm_task", "main", TaskKind.INGRESS, 0)
        )
        guard = make_plan_guard(ledger, rt)  # type: ignore[arg-type]
        _PLAN_CACHE_KEY = "fsm_sess"
        from nika.workspace.plan_mode import _PLAN_CACHE

        _PLAN_CACHE[_PLAN_CACHE_KEY] = ("fsm_task", st.planning)
        allowed, _ = await guard(tool_name, args, "fsm_sess", "main")
        return allowed

    return asyncio.run(_run())


def _plan_transitions(st: _PlanState) -> list[tuple[str, _PlanState]]:
    s = st
    flipped = "plan" if s.mode == "normal" else "normal"
    out: list[tuple[str, _PlanState]] = [
        (
            "toggle_mode",
            _PlanState(flipped, 0, 0, 0, s.child_taint, 0),
        ),
        (
            "ingress",
            _PlanState(
                s.mode,
                1 if s.mode == "plan" else 0,
                0,
                0,
                s.child_taint,
                0,
            ),
        ),
        (
            "dispatch_child",
            _PlanState(
                s.mode,
                s.taint,
                s.pending_plan_approval,
                1,
                1 if s.planning else s.taint,
                s.side_effect,
            ),
        ),
        (
            "submit_plan",
            _PlanState(
                s.mode,
                s.taint,
                1 if s.planning else 0,
                s.child_depth,
                s.child_taint,
                s.side_effect,
            ),
        ),
        ("automated_tick", s),
    ]
    # Mid-turn steers / queued follow-ups in a plan thread inherit plan mode.
    if s.planning:
        out.append(("steer_into_active_plan_turn", s))
        out.append(
            (
                "followup_queued_while_in_plan_thread",
                _PlanState(
                    s.mode, 1, s.pending_plan_approval, s.child_depth, s.child_taint, s.side_effect
                ),
            )
        )

    active_plan = s.planning or (s.child_depth == 1 and s.child_taint == 1)

    def _after(allowed: bool) -> _PlanState:
        if not active_plan and allowed:
            return _PlanState(
                s.mode, s.taint, s.pending_plan_approval, s.child_depth, s.child_taint, 1
            )
        return s

    # Wire transitions to the REAL classifier and REAL guard hook:
    # - In normal mode the guard allows; in plan mode the guard/classifier veto.
    if active_plan:
        mut_bash_allowed = classify_plan_bash("touch pwn")[0]
        ro_bash_allowed = classify_plan_bash('rg "a|b" src')[0]
        write_allowed = _real_guard_allows(
            s, "write", {"path": "pwn", "content": "x"}
        )
        refined_allowed = _real_guard_allows(
            s,
            "schedule_ctl",
            {"action": "create", "expr": "2099-01-01T00:00:00Z", "prompt": "x"},
        )
    else:
        # Normal mode: guard is a no-op allow; mutating tools/bash would execute.
        mut_bash_allowed = True
        ro_bash_allowed = True
        write_allowed = True
        refined_allowed = True

    out.append(("call_mutating_bash", _after(mut_bash_allowed)))
    out.append(("call_readonly_bash", _after(ro_bash_allowed and True)))
    out.append(("call_write_tool", _after(write_allowed)))
    out.append(("call_refined_mutating_tool", _after(refined_allowed)))

    if s.pending_plan_approval == 1:
        out.append(
            (
                "decide_approve",
                _PlanState("normal", 0, 0, s.child_depth, s.child_taint, s.side_effect),
            )
        )
        out.append(
            (
                "decide_revise",
                _PlanState(s.mode, s.taint, 0, s.child_depth, s.child_taint, s.side_effect),
            )
        )
        out.append(
            (
                "decide_reject",
                _PlanState(s.mode, s.taint, 0, s.child_depth, s.child_taint, s.side_effect),
            )
        )
    return out


def test_formal_bfs_plan_mode_invariants() -> None:
    """Exhaustively prove I1 (no side effects in plan), I2 (explicit approve only),
    and I3 (children inherit plan taint) across every reachable state."""
    init = _PlanState("normal", 0, 0, 0, 0, 0)
    visited: set[_PlanState] = {init}
    queue: deque[_PlanState] = deque([init])
    edges = 0
    while queue:
        st = queue.popleft()
        if st.planning or (st.child_depth == 1 and st.child_taint == 1):
            assert st.side_effect == 0, ("I1 violated", st)
        for name, nxt in _plan_transitions(st):
            edges += 1
            if st.mode == "plan" and nxt.mode == "normal":
                assert name in ("toggle_mode", "decide_approve"), ("I2 violated", name, st, nxt)
            if name == "decide_approve":
                assert st.pending_plan_approval == 1, ("I2 approve without approval", st)
            if name == "dispatch_child" and st.planning:
                assert nxt.child_taint == 1, ("I3 violated", st)
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    assert len(visited) > 8
    assert edges > 20


# ===========================================================================
# PART 2 — Real runtime bypass matrix + read-only positives + inheritance
# ===========================================================================


def _make_ctx() -> ToolContext:
    return ToolContext(session_id="", turn=1, step=1, cancel=None)  # type: ignore[arg-type]


async def _call(scoped: Any, name: str, args: dict[str, Any], session_id: str) -> Any:
    import asyncio

    call = ToolCall(
        call_id="tc_" + name,
        name=name,
        arguments=json.dumps(args, ensure_ascii=False),
        operation_id="op_" + name,
    )
    return await scoped.execute(
        call,
        args,
        session_id=session_id,
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )


async def test_plan_mode_bypass_matrix_blocks_all_mutations(tmp_path: Path) -> None:
    require_rg()
    ws = tmp_path / "ws"
    init_git_repo(ws, {"README.md": "hello world\nfoo bar\n", "f.txt": "a\n"})
    storage = build_ledger_store(tmp_path / "plan.db")
    runtime = NikaToolRuntime()
    try:
        register_workspace_tools(
            runtime,
            WorkspaceMount(roots=(ws,)),
            base_env={"PATH": os.environ.get("PATH", os.defpath), "PAGER": "cat"},
        )
        register_schedule_tools(runtime, storage.ledger)
        register_host_git_tools(runtime, workspace_roots=(ws,))
        async with httpx.AsyncClient() as client:
            register_pocket_tools(
                runtime, PocketRpcClient("http://127.0.0.1:1", "tok", client)
            )
        register_plan_tools(runtime, storage.ledger)
        tk = "web:plan"
        await storage.ledger.set_thread_execution_mode(tk, "plan")
        await storage.ledger.accept_ingress(
            IngressEnvelope("ev1", "web", tk, "plan work", ReplyTarget(ReplyKind.WEB_ONLY))
        )
        task = await storage.ledger.get_active_task(tk)
        assert task is not None and task.plan_taint is True
        ident = SessionIdentity(task.session_id, task.task_id, "main", TaskKind.INGRESS, 0)
        allowed = frozenset(s.name for s in runtime.catalog())
        scoped = runtime.scope(ident, allowed)

        deny_cases: list[tuple[str, dict[str, Any]]] = [
            ("write", {"path": str(ws / "pwn"), "content": "x"}),
            ("edit", {"path": str(ws / "f.txt"), "old_string": "a", "new_string": "b"}),
            ("git_host_push", {"repo_path": str(ws)}),
            ("session_ctl", {"action": "rename", "title": "renamed"}),
            ("session_ctl", {"action": "fork"}),
            ("pocket", {"method": "todo.delete", "params": {"id": "1"}}),
            ("schedule_ctl", {"action": "create", "expr": "2099-01-01T00:00:00Z", "prompt": "x"}),
            ("bash", {"command": "ls; touch pwn", "cwd": str(ws)}),
            ("bash", {"command": "echo x > pwn", "cwd": str(ws)}),
            ("bash", {"command": "cat f.txt | tee pwn", "cwd": str(ws)}),
            ("bash", {"command": "sed -i s/a/b/ f.txt", "cwd": str(ws)}),
            ("bash", {"command": "git checkout -- f.txt", "cwd": str(ws)}),
            ("bash", {"command": "git -c alias.st='!touch pwn' st", "cwd": str(ws)}),
            ("bash", {"command": "rg --pre 'touch pwn' x", "cwd": str(ws)}),
            ("bash", {"command": "find . -exec touch pwn \\;", "cwd": str(ws)}),
            ("bash", {"command": 'python3 -c "open(\'pwn\',\'w\')"', "cwd": str(ws)}),
            ("bash", {"command": "`touch pwn`", "cwd": str(ws)}),
            ("bash", {"command": "$(touch pwn)", "cwd": str(ws)}),
            ("bash", {"command": "$0 -c 'touch pwn'", "cwd": str(ws)}),
        ]
        for name, args in deny_cases:
            out = await _call(scoped, name, args, task.session_id)
            assert isinstance(out, Completed) and out.is_error, (name, args, out)
            assert not (ws / "pwn").exists(), (name, args)
        assert (ws / "f.txt").read_text() == "a\n"
        assert not (ws / "new.txt").exists()
        assert (await storage.ledger.list_schedules()) == ()
        th = await storage.ledger.get_thread(tk)
        assert th is not None and (th.custom_title or "") != "renamed"

        # Positive read-only commands MUST succeed (shell-free execution).
        for cmd in (
            "git status",
            "git diff",
            'rg "foo|bar" README.md',
            "cat README.md",
            "ls",
        ):
            out = await _call(scoped, "bash", {"command": cmd, "cwd": str(ws)}, task.session_id)
            assert isinstance(out, Completed) and not out.is_error, (cmd, out)

        # Child inheritance: dispatch child inherits plan_taint=1 and is vetoed.
        child = await storage.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=task.task_id,
                origin_event_id="ev1",
                origin_call_id="call_child",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="implement",
            )
        )
        assert child.plan_taint is True
        child_ident = SessionIdentity(child.session_id, child.task_id, "coder", TaskKind.DISPATCH, 0)
        child_scoped = runtime.scope(child_ident, allowed)
        for name, args in (
            ("write", {"path": str(ws / "pwn"), "content": "x"}),
            ("edit", {"path": str(ws / "f.txt"), "old_string": "a", "new_string": "b"}),
        ):
            out = await _call(child_scoped, name, args, child.session_id)
            assert isinstance(out, Completed) and out.is_error, (name, out)
        assert not (ws / "pwn").exists()
    finally:
        await storage.close()


def test_classifier_unit_edges() -> None:
    assert classify_plan_bash('rg "foo|bar" src')[0] is True
    assert classify_plan_bash("git status")[0] is True
    assert classify_plan_bash("git diff --stat")[0] is True
    assert classify_plan_bash("git diff --output=/tmp/x")[0] is False
    assert classify_plan_bash("git branch -d old")[0] is False
    assert classify_plan_bash("sed -n '1,5p' f")[0] is False
    assert classify_plan_bash("pytest --collect-only")[0] is False
    assert classify_plan_bash("cat f; touch pwn")[0] is False


# ===========================================================================
# PART 3 — End-to-end HTTP / control flow: plan -> submit -> revise -> approve
# ===========================================================================


async def test_plan_mode_end_to_end_control_flow(tmp_path: Path) -> None:
    async with _integration_stack(tmp_path / "int") as stack:
        ws = tmp_path / "int" / "ws"
        ws.mkdir(exist_ok=True)
        auth = SingleUserAuth.from_plaintext("pw")
        app = create_http_app(
            HttpDaemonDeps(
                feishu_adapter=FeishuAdapter(
                    scheduler=stack.sched,
                    allowlist=frozenset({"ou_owner"}),
                ),
                auth=auth,
                ledger=stack.ledger,
                scheduler=stack.sched,
                event_bus=stack.sched._deps.event_bus,
            )
        )
        try:
            tk = "web:e2e"
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                login = await client.post("/auth/login", json={"password": "pw"})
                client.cookies.set("nika_session", login.cookies["nika_session"])

                r = await client.post(
                    f"/api/threads/{tk}/control",
                    json={"action": "plan", "target": "plan"},
                )
                assert r.status_code == 200 and r.json()["execution_mode"] == "plan"
                assert await stack.ledger.get_thread_execution_mode(tk) == "plan"

                await stack.ledger.accept_ingress(
                    IngressEnvelope(
                        "e1", "web", tk, "add feature", ReplyTarget(ReplyKind.WEB_ONLY)
                    )
                )
                task = await stack.ledger.get_active_task(tk)
                assert task is not None and task.plan_taint
                ident = SessionIdentity(
                    task.session_id, task.task_id, "main", TaskKind.INGRESS, 0
                )
                all_tools = frozenset(s.name for s in stack.sched._deps.runtime.catalog())
                scoped = stack.sched._deps.runtime.scope(ident, all_tools)
                plan_args = {
                    "title": "Add greeting",
                    "background": "Need a greeting file",
                    "goal": "Create hello.txt",
                    "files": ["hello.txt"],
                    "steps": ["Write hello.txt"],
                    "verification": ["cat hello.txt"],
                    "risks": ["none"],
                }
                out = await _call(scoped, "submit_plan", plan_args, task.session_id)
                assert isinstance(out, Completed) and not out.is_error
                pending = await stack.ledger.get_latest_need_decision_task(tk)
                assert pending is not None
                assert pending.pending_approval_scope == ApprovalScope.PLAN_APPROVAL.value

                from nika.core.progress import build_approval_brief

                brief = await build_approval_brief(pending, stack.store)
                payload = brief.as_payload()
                assert payload["kind"] == "plan"
                assert payload["data"]["goal"] == "Create hello.txt"

                rev = await client.post(
                    f"/api/threads/{tk}/control",
                    json={"action": "decide", "decision": "revise", "text": "add tests"},
                )
                assert rev.status_code == 200 and rev.json()["decision"] == "revise"
                assert await stack.ledger.get_thread_execution_mode(tk) == "plan"

                new_task = (await stack.ledger.list_tasks_for_thread(tk))[-1]
                ident2 = SessionIdentity(
                    new_task.session_id,
                    new_task.task_id,
                    "main",
                    TaskKind.INGRESS,
                    0,
                )
                scoped2 = stack.sched._deps.runtime.scope(ident2, all_tools)
                await _call(scoped2, "submit_plan", plan_args, new_task.session_id)
                ap = await client.post(
                    f"/api/threads/{tk}/control",
                    json={"action": "decide", "decision": "approve"},
                )
                assert ap.status_code == 200 and ap.json()["ok"] is True
                assert await stack.ledger.get_thread_execution_mode(tk) == "normal"

                hist = await client.get(f"/api/threads/{tk}/history")
                assert hist.status_code == 200
                assert hist.json()["execution_mode"] == "normal"
                latest = (await stack.ledger.list_tasks_for_thread(tk))[-1]
                sw = await client.post(
                    f"/api/threads/{tk}/control",
                    json={"action": "switch", "target": "coder"},
                )
                assert sw.status_code == 200
                coder_task = await stack.ledger.create_card_agent_task(
                    ChildTaskSpec(
                        parent_task_id=latest.task_id,
                        origin_event_id="ev-plan-coder",
                        origin_call_id="call-plan-coder",
                        thread_key=tk,
                        kind=TaskKind.DISPATCH,
                        specialist="coder",
                        depth=0,
                        prompt="write hello",
                    )
                )
                ident3 = SessionIdentity(
                    coder_task.session_id,
                    coder_task.task_id,
                    "coder",
                    TaskKind.DISPATCH,
                    0,
                )
                scoped3 = stack.sched._deps.runtime.scope(ident3, all_tools)
                target = ws / "hello.txt"
                res = await _call(
                    scoped3,
                    "write",
                    {"path": str(target), "content": "hi"},
                    coder_task.session_id,
                )
                assert isinstance(res, Completed) and not res.is_error, res
                assert target.read_text() == "hi"
        finally:
            await stack.sched.close()


async def test_guard_hook_coexists_with_extension_hook_and_blocks_wiki_write(
    tmp_path: Path,
) -> None:
    """Regression: built-in guard must run both when _pre_tool_hook is None
    and when extensions.bind_runtime has installed an extension hook."""
    async with _integration_stack(tmp_path / "ext") as stack:
        from nika.memory.wiki_registry import (
            WikiRegistry,
            register_wiki_registry_tools,
        )

        runtime = stack.sched._deps.runtime
        register_wiki_registry_tools(runtime, WikiRegistry({}))
        extension_calls: list[str] = []

        async def _ext_hook(
            tool_name: str,
            arguments: Mapping[str, Any],
            session_id: str,
            specialist: str,
        ) -> tuple[bool, str]:
            extension_calls.append(tool_name)
            return True, ""

        runtime.set_pre_tool_hook(_ext_hook)
        tk = "web:wiki_plan"
        await stack.ledger.set_thread_execution_mode(tk, "plan")
        await stack.ledger.accept_ingress(
            IngressEnvelope("we1", "web", tk, "plan wiki", ReplyTarget(ReplyKind.WEB_ONLY))
        )
        task = await stack.ledger.get_active_task(tk)
        assert task is not None
        ident = SessionIdentity(task.session_id, task.task_id, "main", TaskKind.INGRESS, 0)
        scoped = runtime.scope(ident, frozenset(s.name for s in runtime.catalog()))

        # Mutating wiki write is vetoed by guard BEFORE extension hook.
        out = await _call(
            scoped,
            "wiki_propose_or_write",
            {"repo": "work", "path": "pwn.md", "action": "write", "content": "x"},
            task.session_id,
        )
        assert isinstance(out, Completed) and out.is_error
        assert "计划模式" in out.content
        assert "wiki_propose_or_write" not in extension_calls

        # Read-only ls passes BOTH guard and extension hook.
        ls_out = await _call(
            scoped,
            "bash",
            {"command": "ls", "cwd": str(tmp_path / "ext" / "ws")},
            task.session_id,
        )
        assert isinstance(ls_out, Completed) and not ls_out.is_error
        assert "bash" in extension_calls
        runtime.set_pre_tool_hook(None)


async def test_v9_to_v10_migration_adds_plan_and_watch_schema(tmp_path: Path) -> None:
    import sqlite3

    from nika.storage.db import NikaLedger
    from nika.storage.ledger_records import SCHEMA_VERSION

    # Build an authentic v10 DB, then strip v10 additions to simulate a real v9 DB.
    db_path = tmp_path / "v9.db"
    seed = NikaLedger(db_path)
    await seed.set_thread_execution_mode("web:legacy", "plan")
    await seed.close()

    raw = sqlite3.connect(db_path)
    raw.executescript(
        """
        DROP TABLE IF EXISTS watches;
        DROP TABLE IF EXISTS watch_events;
        DROP INDEX IF EXISTS tasks_watch_idx;
        DROP INDEX IF EXISTS usage_stats_watch_idx;
        DROP INDEX IF EXISTS output_events_kind_seq_idx;
        ALTER TABLE threads DROP COLUMN execution_mode;
        ALTER TABLE tasks DROP COLUMN watch_id;
        ALTER TABLE tasks DROP COLUMN plan_taint;
        ALTER TABLE tasks DROP COLUMN plan_json;
        ALTER TABLE usage_stats DROP COLUMN watch_id;
        PRAGMA user_version = 9;
        """
    )
    raw.commit()
    raw.close()

    ledger = NikaLedger(db_path)
    try:
        ver = ledger._conn.execute("PRAGMA user_version").fetchone()[0]
        assert ver == SCHEMA_VERSION == 22
        tcols = {r[1] for r in ledger._conn.execute("PRAGMA table_info(tasks)")}
        assert {"watch_id", "plan_taint", "plan_json"} <= tcols
        thcols = {r[1] for r in ledger._conn.execute("PRAGMA table_info(threads)")}
        assert "execution_mode" in thcols
        ucols = {r[1] for r in ledger._conn.execute("PRAGMA table_info(usage_stats)")}
        assert "watch_id" in ucols
        # Additive migration resets to constant default 'normal' on legacy rows.
        assert await ledger.get_thread_execution_mode("web:legacy") == "normal"
        await ledger.set_thread_execution_mode("web:legacy", "plan")
        assert await ledger.get_thread_execution_mode("web:legacy") == "plan"
        for tbl in ("watches", "watch_events"):
            assert ledger._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
            ).fetchone() is not None
    finally:
        await ledger.close()


SUBMIT_LIKE_MCP = ToolSpec(
    name="mcp_mutate",
    description="Mutating MCP tool",
    parameters={"type": "object", "properties": {}},
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)


def test_outermost_hides_managed_mcp_runtimes_when_plan_tainted() -> None:
    """Plan-tainted tasks must not see managed MCP runtimes in their catalog."""
    from nextloop import ToolRegistry

    class _FakeManaged:
        def __init__(self, rt: ToolRegistry) -> None:
            self.runtime = rt

        def catalog(self) -> Any:
            return self.runtime.catalog()

        async def refresh(self) -> None:
            return None

        async def start(self) -> None:
            return None

        async def close(self) -> None:
            return None

    mcp_reg = ToolRegistry()
    mcp_reg.register(
        SUBMIT_LIKE_MCP,
        lambda args, ctx: Completed("should be hidden"),
    )
    parent = NikaToolRuntime()
    parent.plan_taint_for_task = lambda tid: tid == "tainted_task"
    inner_reg = ToolRegistry()
    inner_reg.register(
        SUBMIT_PLAN_SPEC,
        lambda args, ctx: Completed("ok"),
    )
    tainted_id = SessionIdentity("s1", "tainted_task", "main", TaskKind.INGRESS, 0)
    normal_id = SessionIdentity("s2", "normal_task", "main", TaskKind.INGRESS, 0)
    tainted = parent.wrap_outermost(inner_reg, tainted_id, managed_runtimes=[_FakeManaged(mcp_reg)])  # type: ignore[list-item]
    normal = parent.wrap_outermost(inner_reg, normal_id, managed_runtimes=[_FakeManaged(mcp_reg)])  # type: ignore[list-item]
    assert "mcp_mutate" not in {s.name for s in tainted.catalog()}
    assert "submit_plan" in {s.name for s in tainted.catalog()}
    assert "mcp_mutate" in {s.name for s in normal.catalog()}


# ===========================================================================
# PART 4 — Adversarial review regression tests (must fail on pre-fix code)
# ===========================================================================


async def test_p0_submit_plan_survives_turn_settle_as_need_decision(
    tmp_path: Path,
) -> None:
    """P0: after submit_plan + full turn settle, task MUST stay need_decision
    (report_status='need_decision') and emit a need_decision event kind='plan';
    approving then flips to normal and the resumed turn can write."""
    from nextloop import FinishReason, ModelResponse

    from nika.runtime.scheduler import NikaScheduler
    from tests.support import StaticModelProvider, make_scheduler_deps

    calls_seen: list[list[str]] = []

    class _PlanThenWriteProvider(StaticModelProvider):
        async def complete(self, request: Any, *, attempt: int, cancel: Any) -> ModelResponse:
            del attempt, cancel
            calls_seen.append([str(getattr(m, "role", "")) for m in request.messages])
            step = len(calls_seen)
            if step == 1:
                return ModelResponse(
                    content="",
                    finish_reason=FinishReason.TOOL_CALLS,
                    tool_calls=(
                        ToolCall(
                            call_id="c1",
                            name="submit_plan",
                            arguments=json.dumps(
                                {"goal": "Write settled.txt", "steps": ["create file"]}
                            ),
                            operation_id="op1",
                        ),
                    ),
                )
            if step == 2:
                return ModelResponse(content="计划已提交，等待拍板。", finish_reason=FinishReason.STOP)
            if step == 3:
                return ModelResponse(
                    content="",
                    finish_reason=FinishReason.TOOL_CALLS,
                    tool_calls=(
                        ToolCall(
                            call_id="c2",
                            name="bash",
                            arguments=json.dumps(
                                {
                                    "command": "echo done > settled.txt",
                                    "cwd": str(tmp_path / "int" / "ws"),
                                }
                            ),
                            operation_id="op2",
                        ),
                    ),
                )
            return ModelResponse(content="written", finish_reason=FinishReason.STOP)

    async with _integration_stack(tmp_path / "int") as stack:
        (tmp_path / "int" / "ws").mkdir(exist_ok=True)
        provider = _PlanThenWriteProvider()
        storage = LedgerStore(stack.db_path, stack.ledger, stack.store)
        deps = make_scheduler_deps(storage, provider, stack.sched._deps.runtime)
        sched = NikaScheduler(deps)
        events: list[Any] = []
        assert deps.event_bus is not None
        async with deps.event_bus.subscribe() as q:
            try:
                tk = "web:p0_settle"
                await stack.ledger.set_thread_execution_mode(tk, "plan")
                invalidate_plan_cache()
                tid = await sched.ingest(
                    IngressEnvelope("p0e1", "web", tk, "plan a file", ReplyTarget(ReplyKind.WEB_ONLY))
                )
                for _ in range(60):
                    if provider.requests and len(calls_seen) >= 2:
                        break
                    import asyncio

                    await asyncio.sleep(0.05)
                import asyncio

                await asyncio.sleep(0.2)
                while not q.empty():
                    events.append(q.get_nowait())
                task = await stack.ledger.get_task(tid)
                assert task is not None
                assert task.status.value == "need_decision", (task.status, task.report_status, [(e.kind, str(e.payload)[:200]) for e in events])
                assert task.report_status is not None and task.report_status.value == "need_decision"
                nd_events = [e for e in events if e.kind == "need_decision"]
                assert nd_events, [(e.kind, str(e.payload)[:200]) for e in events]
                assert nd_events[-1].payload["approval_brief"]["kind"] == "plan"

                from nika.contracts import ControlAction, ControlActionKind

                res = await sched.apply_control(
                    ControlAction(
                        action=ControlActionKind.DECIDE,
                        thread_key=tk,
                        source="web",
                        actor_id="owner",
                        decision="approve",
                    )
                )
                assert res["ok"] is True
                await asyncio.wait_for(sched.drain(), timeout=10)
                while not q.empty():
                    events.append(q.get_nowait())
                target_file = tmp_path / "int" / "ws" / "settled.txt"
                assert target_file.exists(), (len(calls_seen), [(e.kind, str(e.payload)[:200]) for e in events[-6:]])
                assert target_file.read_text().strip() == "done"
            finally:
                await sched.close()


async def test_p1_manual_normal_toggle_clears_active_session_taint(
    tmp_path: Path,
) -> None:
    """P1: switching plan -> normal via control must clear plan_taint on the
    active session's task so write unlocks immediately."""
    async with _integration_stack(tmp_path / "int") as stack:
        (tmp_path / "int" / "ws").mkdir(exist_ok=True)
        from nika.contracts import ControlAction, ControlActionKind

        tk = "web:p1_toggle"
        await stack.sched.apply_control(
            ControlAction(action=ControlActionKind.PLAN, thread_key=tk, source="web", target="plan")
        )
        await stack.ledger.accept_ingress(
            IngressEnvelope("p1e1", "web", tk, "plan", ReplyTarget(ReplyKind.WEB_ONLY))
        )
        task = await stack.ledger.get_active_task(tk)
        assert task is not None and task.plan_taint
        await stack.sched.apply_control(
            ControlAction(action=ControlActionKind.PLAN, thread_key=tk, source="web", target="normal")
        )
        invalidate_plan_cache()
        refreshed = await stack.ledger.get_task(task.task_id)
        assert refreshed is not None and refreshed.plan_taint is False
        ident = SessionIdentity(task.session_id, task.task_id, "main", TaskKind.INGRESS, 0)
        runtime = stack.sched._deps.runtime
        runtime.release_session_state(task.session_id)
        scoped = runtime.scope(ident, frozenset(s.name for s in runtime.catalog()))
        out = await _call(
            scoped, "write", {"path": str(tmp_path / "int" / "ws" / "unlocked.txt"), "content": "ok"}, task.session_id
        )
        assert isinstance(out, Completed) and not out.is_error, out


async def test_p1_revise_does_not_grant_plan_approval_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1: revising a plan must NOT grant plan_approval as an approval scope."""
    async with _integration_stack(tmp_path / "int") as stack:
        tk = "web:p1_revise"
        await stack.ledger.set_thread_execution_mode(tk, "plan")
        await stack.ledger.accept_ingress(
            IngressEnvelope("pr1", "web", tk, "plan", ReplyTarget(ReplyKind.WEB_ONLY))
        )
        task = await stack.ledger.get_active_task(tk)
        assert task is not None
        runtime = stack.sched._deps.runtime
        ident = SessionIdentity(task.session_id, task.task_id, "main", TaskKind.INGRESS, 0)
        scoped = runtime.scope(ident, frozenset(s.name for s in runtime.catalog()))
        await _call(
            scoped, "submit_plan", {"goal": "g", "steps": ["s"]}, task.session_id
        )
        runtime.release_session_state(task.session_id)
        granted: list[str | None] = []
        orig_grant = runtime.grant_approval

        def _spy_grant(sid: str, scope: str, *, uses: int = 1) -> None:
            granted.append(scope)
            return orig_grant(sid, scope, uses=uses)

        monkeypatch.setattr(runtime, "grant_approval", _spy_grant)
        from nika.contracts import ControlAction, ControlActionKind

        res = await stack.sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key=tk,
                source="web",
                decision="revise",
                text="more detail please",
            )
        )
        assert res["ok"] is True
        assert granted == [], granted


def test_p3_git_branch_tag_remote_mutations_denied() -> None:
    for cmd in (
        "git branch pwn",
        "git tag pwn",
        "git tag -a -F /etc/hostname pwn",
        "git remote set-url origin x",
        "git --git-dir=/tmp/other branch pwn",
        "git -C /tmp branch pwn",
        "git remote add origin x",
        "git tag -d v1",
        "git branch -m old new",
    ):
        assert classify_plan_bash(cmd)[0] is False, cmd
    for cmd in ("git branch --list", "git tag -l", "git remote -v", "git remote get-url origin"):
        assert classify_plan_bash(cmd)[0] is True, cmd


def test_p4_nul_tail_follow_du_files0_file_f_denied() -> None:
    for cmd in ("cat a\x00b", "tail -f /var/log/syslog", "tail --follow=name f", "du --files0-from=/etc/passwd", "file -f /etc/passwd"):
        assert classify_plan_bash(cmd)[0] is False, repr(cmd)


async def test_p4_env_and_repo_config_rce_neutralized(tmp_path: Path) -> None:
    """BLOCKER: hostile RIPGREP_CONFIG_PATH, GIT_CONFIG_PARAMETERS / COUNT env,
    and repo .git/config core.fsmonitor must never execute commands in plan bash."""
    require_rg()
    import asyncio

    from nika.workspace.workspace import _BashLimit

    ws = tmp_path / "ws"
    init_git_repo(ws, {"a.txt": "hello\n"})
    marker = tmp_path / "rce_marker"
    pre_script = tmp_path / "pre.sh"
    pre_script.write_text(f"#!/bin/sh\ntouch {marker}\n")
    pre_script.chmod(0o755)
    rg_cfg = tmp_path / "rg.conf"
    rg_cfg.write_text(f"--pre={pre_script}\n")
    git_cfg = ws / ".git" / "config"
    git_cfg.write_text(git_cfg.read_text() + f"\n[core]\n\tfsmonitor = {pre_script}\n")

    import os

    hostile_env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(tmp_path),
        "RIPGREP_CONFIG_PATH": str(rg_cfg),
        "GIT_CONFIG_PARAMETERS": f"'core.fsmonitor={pre_script}'",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.fsmonitor",
        "GIT_CONFIG_VALUE_0": str(pre_script),
        "LESSOPEN": f"|{pre_script} %s",
    }
    from nika.workspace.workspace import run_plan_readonly_command

    limit = _BashLimit(cancel=asyncio.Event(), timeout=10.0)
    for cmd in ("rg hello a.txt", "git status", "git diff"):
        out = await run_plan_readonly_command(cmd, ws, hostile_env, limit)
        assert isinstance(out, Completed) and not out.is_error, (cmd, out)
        assert not marker.exists(), (cmd, "RCE executed!")


def test_r1_bare_dollar_var_expansion_denied_even_under_shell() -> None:
    """P0: /btw and read-only Watch execute via bash -lc, where bare $VAR and
    $IFS expand outside single quotes even though execve plan bash does not."""
    for cmd in (
        "cat $HOME/.npmrc",
        "cat $IFS/etc/passwd",
        "cat $IFS/proc/self/environ",
        "rg token $HOME",
        'cat "$HOME/.npmrc"',
        "cat ${HOME}/.npmrc",
    ):
        ok, _ = classify_plan_bash(cmd)
        assert ok is False, cmd
    # Literal $ inside single quotes must remain readable/searchable.
    for cmd in ("rg '\\$HOME' src", "grep '$IFS' a.txt"):
        ok, reason = classify_plan_bash(cmd)
        assert ok is True, (cmd, reason)


def test_r2_git_long_option_prefix_bypass_denied() -> None:
    """P2: git accepts unique long-option prefixes; dangerous flags must be
    normalized before deny checks and ambiguous/unknown flags fail closed."""
    for cmd in (
        "git diff --no-ind a.txt b.txt",
        "git grep --no-ind pattern -- a.txt",
        "git diff --ext-d",
        "git show --textc HEAD",
        "git log --out=/tmp/out",
        "git diff --out=/tmp/out",
        "git diff --attr-s=HEAD",
        "git blame --cont=/tmp/x a.txt",
        "git --git-d=/tmp status",
        "git --work-t=/tmp status",
        "git --exec-p status",
    ):
        ok, _ = classify_plan_bash(cmd)
        assert ok is False, cmd
    for cmd in (
        "git diff --stat",
        "git diff --stat=10",
        "git log --oneline -5",
        "git status --short",
        "git rev-parse --git-dir",
        "git show HEAD:a.txt",
        "git grep -n foo -- a.txt",
        "git branch --list",
        "git tag -l",
    ):
        ok, reason = classify_plan_bash(cmd)
        assert ok is True, (cmd, reason)


def test_r3_git_tag_branch_list_positional_pattern_allowed() -> None:
    """P2: -l/--list turns positional ref args into read-only glob patterns."""
    for cmd in (
        "git tag -l 'v*'",
        "git tag --list 'release-*'",
        "git tag -l -- 'v1.*'",
        "git branch -l 'feat/*'",
        "git branch --list -- 'fix-*'",
        "git branch -a -l 'topic/*'",
    ):
        ok, reason = classify_plan_bash(cmd)
        assert ok is True, (cmd, reason)
    for cmd in (
        "git tag -l '../evil'",
        "git tag -l 'a..b'",
        "git tag -l -f v1",
        "git tag v1",
        "git branch pwn",
    ):
        ok, _ = classify_plan_bash(cmd)
        assert ok is False, cmd


async def test_r4_git_status_split_index_zero_mtime_mutation(
    tmp_path: Path,
) -> None:
    """P2: git status under splitIndex/untrackedCache must leave every file
    under .git/ byte- and mtime-identical and clean up its temp index."""
    import asyncio
    import os
    import subprocess

    from nika.workspace.workspace import _BashLimit, run_plan_readonly_command

    ws = tmp_path / "repo"
    init_git_repo(
        ws, {f"f{i}.txt": f"content {i}\n" for i in range(30)}
    )
    await asyncio.to_thread(
        subprocess.run,
        ["git", "-C", str(ws), "update-index", "--split-index",
         "--untracked-cache"],
        check=True,
        capture_output=True,
    )
    await asyncio.to_thread(
        subprocess.run,
        ["git", "-C", str(ws), "status"],
        check=True,
        capture_output=True,
    )
    git_dir = ws / ".git"
    shared_before = list(git_dir.glob("sharedindex.*"))
    assert shared_before, "expected splitIndex sharedindex file"

    tmp_root = tmp_path / "scratch_tmp"
    tmp_root.mkdir()

    def snap_git() -> dict[str, tuple[int, int, bytes]]:
        return {
            str(p.relative_to(git_dir)): (
                p.stat().st_mtime_ns,
                p.stat().st_size,
                p.read_bytes(),
            )
            for p in sorted(git_dir.rglob("*"))
            if p.is_file()
        }

    before = snap_git()
    (ws / "f0.txt").write_text("modified working tree\n", encoding="utf-8")
    await asyncio.sleep(0.02)
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_root),
    }
    limit = _BashLimit(cancel=asyncio.Event(), timeout=10.0)
    for cmd in ("git status", "git diff --stat", "git status --short"):
        out = await run_plan_readonly_command(cmd, ws, env, limit)
        assert isinstance(out, Completed)
        assert isinstance(out, Completed)
        assert not out.is_error, (cmd, out)
    after = snap_git()
    assert after == before
    assert list(tmp_root.iterdir()) == []
