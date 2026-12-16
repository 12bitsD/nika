"""Issue #26: `/btw` read-only side-channel mode + readonly bash/git hardening."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import httpx
from nextloop import (
    CandidateRequest,
    Completed,
    EventType,
    FinishReason,
    ModelResponse,
    NewEvent,
    SurfaceOp,
    ToolCall,
)

from nika.contracts import (
    RESERVED_SLASH_NAMES,
    ApprovalScope,
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SessionIdentity,
    TaskKind,
    TaskStatus,
    extract_btw_body,
    is_btw_prompt,
)
from nika.core.tools import NikaToolRuntime
from nika.im.feishu import FeishuAdapter, RecordedFeishuTransport
from nika.im.lark_tools import register_lark_cli_tools
from nika.im.pocket import PocketRpcClient, register_pocket_tools
from nika.memory.wiki import WikiMount, register_wiki_tools
from nika.runtime.btw_mode import (
    BTW_ALLOWED_TOOLS,
    BTW_CONTEXT_MAX_BYTES,
    BTW_CONTEXT_MAX_CHARS,
    make_btw_guard,
    render_btw_snapshot,
)
from nika.runtime.feishu_commands import HELP_TEXT, handle_feishu_slash_command
from nika.runtime.scheduler import NikaScheduler
from nika.runtime.sessions import register_session_tools
from nika.skills.skill_admin import SkillAdmin, register_skill_admin
from nika.watch.schedules import register_schedule_tools
from nika.watch.watches import register_watch_tools
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from nika.workspace.plan_mode import classify_plan_bash, register_plan_tools
from nika.workspace.workspace import (
    WorkspaceMount,
    _BashLimit,
    register_workspace_tools,
    run_plan_readonly_command,
)
from tests.support import (
    REPO_ROOT,
    build_ledger_store,
    chat_message_payload,
    init_git_repo,
    load_integration_packs,
    make_scheduler_deps,
    record_session_turn,
    require_rg,
    wait_for_condition,
)
from tests.support import (
    STATIC_URI as _STATIC,
)
from tests.support import (
    run_web_module as _run_node,
)


class BtwProbeProvider:
    """Scripted provider that records every prompt and tool catalog."""

    def __init__(self) -> None:
        self.requests: list[CandidateRequest] = []
        self.gate: asyncio.Event | None = None
        self.tool_plan: list[ToolCall] = []

    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        del attempt
        self.requests.append(request)
        if self.gate is not None:
            await self.gate.wait()
        if cancel.is_set():
            raise asyncio.CancelledError
        if self.tool_plan:
            return ModelResponse(
                tool_calls=(self.tool_plan.pop(0),),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        return ModelResponse(
            content="⚡ 旁路回答完成",
            finish_reason=FinishReason.STOP,
        )


def _auth_headers(sched_or_auth: Any = None) -> dict[str, str]:
    from nika.web.auth import SESSION_COOKIE_NAME

    auth = (
        sched_or_auth
        if isinstance(sched_or_auth, SingleUserAuth)
        else SingleUserAuth.from_plaintext("test-token")
    )
    outcome = auth.login("127.0.0.1", "test-token")
    return {"Cookie": f"{SESSION_COOKIE_NAME}={outcome.token}"}


def _make_app(sched: NikaScheduler, storage: Any) -> Any:
    auth = SingleUserAuth.from_plaintext("test-token")
    return create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=sched, allowlist=frozenset({"ou_owner"})
            ),
            auth=auth,
            ledger=storage.ledger,
            scheduler=sched,
            event_bus=sched._deps.event_bus,
        )
    )


def _table_counts(db_path: Path) -> dict[str, int]:
    conn = sqlite3.connect(str(db_path))
    try:
        tables = (
            "threads",
            "tasks",
            "session_events",
            "output_events",
            "search_docs",
        )
        return {
            t: int(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])
            for t in tables
        }
    finally:
        conn.close()


def _register_full_readonly_stack(
    tmp_path: Path, runtime: NikaToolRuntime, storage: Any, ws: Path
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    register_session_tools(runtime, storage.store, storage.ledger, None)
    register_schedule_tools(runtime, storage.ledger)
    register_plan_tools(runtime, storage.ledger)
    register_watch_tools(runtime, storage.ledger)
    register_lark_cli_tools(runtime)
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(ws,), scratch_roots=(scratch,)),
        base_env={"PATH": os.environ.get("PATH", os.defpath)},
    )
    register_wiki_tools(
        runtime,
        WikiMount(work=ws / "wiki_work", personal=None, scratch_roots=(scratch,)),
        extra_read_roots=(ws,),
    )
    async_client = httpx.AsyncClient()
    register_pocket_tools(
        runtime, PocketRpcClient("http://127.0.0.1:1", "tok", async_client)
    )
    admin = SkillAdmin(
        repo_root=REPO_ROOT,
        home_dir=tmp_path / "skills_admin",
        runtime=runtime,
    )
    register_skill_admin(runtime, admin=admin)


async def test_btw_never_steers_queues_or_clears_need_decision(
    tmp_path: Path,
) -> None:
    """Adversarial #1 / INV-26-1: running, queued, need_decision, plan mode."""
    ws = tmp_path / "ws"
    init_git_repo(ws, {"a.txt": "hello\n"})
    storage = build_ledger_store(tmp_path / "btw1.db")
    provider = BtwProbeProvider()
    runtime = NikaToolRuntime()
    register_workspace_tools(runtime, WorkspaceMount(roots=(ws,)))
    packs = load_integration_packs(runtime)
    deps = make_scheduler_deps(storage, provider, runtime, packs=packs)
    sched = NikaScheduler(deps)
    try:
        app = _make_app(sched, storage)
        tk = "web:main_iso"
        for state in ("running", "queued", "need_decision", "plan"):
            await storage.ledger.cancel_open_card_tasks(tk)
            await storage.ledger.set_thread_execution_mode(
                tk, "plan" if state == "plan" else "normal"
            )
            out = await storage.ledger.accept_ingress(
                IngressEnvelope(
                    f"ev_{state}",
                    "web",
                    tk,
                    "主任务输入",
                    ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            task = out.task
            assert task is not None
            if state == "running":
                await storage.ledger.set_task_status(
                    task.task_id, TaskStatus.RUNNING
                )
            elif state == "need_decision":
                await storage.ledger.set_task_status(
                    task.task_id, TaskStatus.NEED_DECISION
                )
                await storage.ledger.record_report(
                    task.task_id,
                    ReportStatus.NEED_DECISION,
                    "需要拍板",
                    approval_scope=ApprovalScope.LARK_HIGH_RISK.value,
                )
            await record_session_turn(
                storage.store,
                task.session_id,
                1,
                [
                    (EventType.TURN_START, 0, {}),
                    (
                        EventType.USER_MESSAGE,
                        1,
                        chat_message_payload("user", "主任务输入"),
                    ),
                ],
            )
            before_thread = await storage.ledger.get_thread(tk)
            before_task = await storage.ledger.get_task(task.task_id)
            assert before_thread is not None and before_task is not None
            before_counts = _table_counts(storage.path)
            runners_before = set(sched._runs._runners)
            wakes_before = set(sched._runs._wakes)
            steers_before = dict(sched._runs._pending_steers)

            # Misrouted /btw to POST /messages must 400 and never ingest.
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test.local",
            ) as client:
                login = await client.post(
                    "/auth/login", json={"password": "test-token"}
                )
                assert login.status_code == 200
                bad = await client.post(
                    f"/api/threads/{tk}/messages",
                    json={"text": "/btw 不要打断主任务"},
                )
                assert bad.status_code == 400
                assert bad.json()["error"] == "use_btw_endpoint"
                assert _table_counts(storage.path) == before_counts

                res = await client.post(
                    f"/api/threads/{tk}/btw",
                    json={"text": "这个仓库干嘛的"},
                )
                assert res.status_code == 200
                body = res.text
                assert "event: btw_start" in body
                assert "event: btw_done" in body
                assert "旁路回答完成" in body

            await wait_for_condition(
                lambda: asyncio.sleep(0, result=not sched._btw_runner.active_handles)
            )
            after_thread = await storage.ledger.get_thread(tk)
            after_task = await storage.ledger.get_task(task.task_id)
            assert after_thread is not None and after_task is not None
            assert after_thread.active_task_id == before_thread.active_task_id
            assert after_thread.last_session_id == before_thread.last_session_id
            assert after_thread.focus_specialist == before_thread.focus_specialist
            assert after_task.status == before_task.status
            assert (
                after_task.pending_approval_scope
                == before_task.pending_approval_scope
            )
            assert _table_counts(storage.path) == before_counts
            assert set(sched._runs._runners) == runners_before
            assert set(sched._runs._wakes) == wakes_before
            assert dict(sched._runs._pending_steers) == steers_before
    finally:
        await sched.close()
        await storage.close()


async def test_btw_readonly_tool_veto_matrix_dynamic_refiner(
    tmp_path: Path,
) -> None:
    """Adversarial #2 / INV-26-2: catalog + validate + execute + guard."""
    require_rg()
    ws = tmp_path / "ws"
    init_git_repo(ws, {"a.txt": "hello foo\n"})
    storage = build_ledger_store(tmp_path / "btw2.db")
    runtime = NikaToolRuntime()
    _register_full_readonly_stack(tmp_path, runtime, storage, ws)
    provider = BtwProbeProvider()
    sched = NikaScheduler(make_scheduler_deps(storage, provider, runtime))
    try:
        runner = sched._btw_runner
        sid = "btw_sess_veto"
        ident = SessionIdentity(sid, "btw_t1", "btw", TaskKind.INGRESS, 1)
        from nextloop import InMemoryEventStore

        from nika.runtime.btw_mode import BtwHandle

        handle = BtwHandle("btw_t1", sid, "web:v", "q")
        tools, _ = runner._build_tools_and_config(handle, InMemoryEventStore())
        visible = {s.name for s in tools.catalog()}
        assert visible <= BTW_ALLOWED_TOOLS
        assert "read" in visible and "bash" in visible and "grep" in visible

        denied_calls: list[tuple[str, dict[str, Any]]] = [
            ("session_ctl", {"action": "fork"}),
            ("session_ctl", {"action": "rename", "title": "x"}),
            ("session_ctl", {"action": "working_context", "text": "x"}),
            ("pocket", {"method": "todo.add", "params": {"title": "x"}}),
            (
                "schedule_ctl",
                {"action": "create", "expr": "2099-01-01T00:00:00Z", "prompt": "x"},
            ),
            ("dispatch_task", {"specialist": "coder", "goal": "write"}),
            ("message_peer", {"specialist": "coder", "message": "x"}),
            ("consult_peer", {"specialist": "eval", "artifact": "a", "question": "q"}),
            ("report_task", {"status": "handoff", "summary": "s", "target": "main"}),
            ("skill_manage", {"action": "install", "name": "evil"}),
            ("write", {"path": str(ws / "pwn"), "content": "x"}),
            ("edit", {"path": str(ws / "a.txt"), "old_text": "hello", "new_text": "x"}),
            ("lark_full", {"args": ["doc", "update"]}),
            ("wiki", {"action": "upsert", "repo": "work", "path": "x.md", "content": "c"}),
            ("bash", {"command": "cat a.txt", "device": "n1", "detach": True}),
            ("bash", {"command": "touch pwn"}),
        ]
        wiki_spec = next(s for s in tools.catalog() if s.name == "wiki")
        assert wiki_spec.parameters["properties"]["action"]["enum"] == ["search"]
        for name, args in denied_calls:
            if name not in ("wiki", "bash"):
                assert name not in visible, name
            call = ToolCall(f"c_{name}", name, json.dumps(args), f"op_{name}")
            valid, issues = tools.validate([call])
            assert not valid and issues, name
            out = await tools.execute(
                call,
                args,
                session_id=sid,
                turn=1,
                step=1,
                cancel=asyncio.Event(),
            )
            assert isinstance(out, Completed) and out.is_error, (name, out)
        assert not (ws / "pwn").exists()
        assert ident.session_id in runtime._sessions

        # Fail-closed guard when identity is missing for a btw session.
        guard = make_btw_guard(runtime)
        ok_missing, _ = await guard("read", {"path": "a.txt"}, "btw_ghost", "")
        assert ok_missing is False
        # Non-btw session without plan mode is untouched by btw guard.
        ok_other, _ = await guard("write", {"path": "x", "content": "y"}, "sess_main", "main")
        assert ok_other is True

        # Positive read-only tools succeed end-to-end.
        for name, args in (
            ("read", {"path": "a.txt"}),
            ("grep", {"pattern": "foo", "path": "a.txt"}),
            ("bash", {"command": "git status", "cwd": str(ws)}),
            ("bash", {"command": "rg foo a.txt", "cwd": str(ws)}),
            ("wiki", {"action": "search", "query": "hello"}),
        ):
            call = ToolCall(f"ok_{name}", name, json.dumps(args), f"ok_{name}")
            valid, issues = tools.validate([call])
            assert valid and not issues, (name, issues)
            out = await tools.execute(
                valid[0].call,
                valid[0].arguments,
                session_id=sid,
                turn=1,
                step=1,
                cancel=asyncio.Event(),
            )
            assert isinstance(out, Completed) and not out.is_error, (name, out)
    finally:
        await sched.close()
        await storage.close()


async def test_btw_git_show_textconv_and_index_write_blocked(
    tmp_path: Path,
) -> None:
    """Adversarial #3 / R26-1 / R26-2: textconv, filter.clean, index mtime, ssh."""
    ws = tmp_path / "ws"
    init_git_repo(ws, {"bin.dat": "binary\n"})
    (ws / "bin.dat").write_bytes(b"\x00\x01hello\n")
    (ws / ".gitattributes").write_text("bin.dat diff=evil filter=evil\n")
    await asyncio.to_thread(subprocess.run, ["git", "add", "."], cwd=ws, check=True)
    await asyncio.to_thread(
        subprocess.run, ["git", "commit", "-qm", "add attrs"], cwd=ws, check=True
    )
    (ws / "bin.dat").write_bytes(b"\x00\x01world\n")

    marker = tmp_path / "rce_marker"
    script = tmp_path / "conv.sh"
    script.write_text(f'#!/bin/sh\ntouch {marker}\ncat "$1"\n', encoding="utf-8")
    script.chmod(0o755)
    cfg_path = ws / ".git" / "config"
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8")
        + f'\n[diff "evil"]\n\tcommand = {script}\n\ttextconv = {script}\n'
        + f"[diff]\n\texternal = {script}\n"
        + f'[filter "evil"]\n\tclean = {script}\n\tsmudge = {script}\n'
        + f"[core]\n\tsshCommand = {script}\n",
        encoding="utf-8",
    )
    limit = _BashLimit(cancel=asyncio.Event(), timeout=10.0)
    env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(tmp_path)}

    idx = ws / ".git" / "index"
    old_mtime = os.stat(idx).st_mtime_ns - 5_000_000_000
    os.utime(idx, ns=(old_mtime, old_mtime))
    before_mtime = os.stat(idx).st_mtime_ns
    before_bytes = idx.read_bytes()

    for cmd in ("git show HEAD", "git log -p -1", "git status", "git diff"):
        out = await run_plan_readonly_command(cmd, ws, env, limit)
        assert isinstance(out, Completed) and not out.is_error, (cmd, out)
        assert not marker.exists(), cmd
    assert os.stat(idx).st_mtime_ns == before_mtime
    assert idx.read_bytes() == before_bytes

    remote_out = await run_plan_readonly_command(
        "git remote show origin", ws, env, limit
    )
    assert isinstance(remote_out, Completed) and remote_out.is_error
    assert not marker.exists()

    # `.git/info/attributes` (including symlink) fails closed.
    info_attrs = ws / ".git" / "info" / "attributes"
    info_attrs.write_text("bin.dat diff=evil\n", encoding="utf-8")
    blocked = await run_plan_readonly_command("git show HEAD", ws, env, limit)
    assert isinstance(blocked, Completed) and blocked.is_error
    info_attrs.unlink()
    outside_attrs = tmp_path / "outside_attrs"
    outside_attrs.write_text("bin.dat diff=evil\n", encoding="utf-8")
    info_attrs.symlink_to(outside_attrs)
    blocked_link = await run_plan_readonly_command("git show HEAD", ws, env, limit)
    assert isinstance(blocked_link, Completed) and blocked_link.is_error
    info_attrs.unlink()
    assert not marker.exists()

    # Worktree commondir resolution also fails closed on info/attributes.
    await asyncio.to_thread(
        subprocess.run,
        ["git", "worktree", "add", "--no-checkout", "-q", str(tmp_path / "wt")],
        cwd=ws,
        check=True,
    )
    marker.unlink(missing_ok=True)
    info_attrs.write_text("bin.dat diff=evil\n", encoding="utf-8")
    wt_out = await run_plan_readonly_command(
        "git status", tmp_path / "wt", env, limit
    )
    assert isinstance(wt_out, Completed) and wt_out.is_error
    info_attrs.unlink()
    assert not marker.exists()

    # End-to-end `/btw` model invoking git show in hostile repo.
    storage = build_ledger_store(tmp_path / "btw_git.db")
    runtime = NikaToolRuntime()
    register_workspace_tools(runtime, WorkspaceMount(roots=(ws,)))
    provider = BtwProbeProvider()
    provider.tool_plan.append(
        ToolCall(
            "tc_git",
            "bash",
            json.dumps({"command": "git show HEAD", "cwd": str(ws)}),
            "op_git",
        )
    )
    sched = NikaScheduler(make_scheduler_deps(storage, provider, runtime))
    try:
        answer = await sched.run_btw_once(
            thread_key="web:git", question="看看最新提交"
        )
        assert "旁路回答完成" in answer
        assert not marker.exists()
    finally:
        await sched.close()
        await storage.close()


async def test_btw_bash_short_option_clusters_and_cwd_escape_denied(
    tmp_path: Path,
) -> None:
    """Adversarial #4 / R26-3 / R26-4: short clusters, tilde, cwd escape."""
    ws = tmp_path / "ws"
    init_git_repo(ws, {"a.txt": "hi\n"})
    evil_repo = tmp_path / "untrusted"
    init_git_repo(evil_repo, {"x.txt": "evil\n"})
    for cmd in (
        "tail -fq /tmp/x",
        "file -C -m /tmp/m",
        "cat /root/.nika/secrets.env",
        "cat ~/.ssh/id_rsa",
        "/../../etc/passwd",
        "grep --regexp=foo /etc/passwd",
        "jq --null-input /etc/passwd",
        "grep -f /root/.nika/secrets.env a.txt",
        "ls /etc",
        "find . -samefile /etc/passwd",
        "jq -rf /tmp/filter a.txt",
    ):
        assert classify_plan_bash(cmd)[0] is False, cmd

    storage = build_ledger_store(tmp_path / "btw_cwd.db")
    runtime = NikaToolRuntime()
    register_workspace_tools(runtime, WorkspaceMount(roots=(ws,)))
    sched = NikaScheduler(
        make_scheduler_deps(storage, BtwProbeProvider(), runtime)
    )
    try:
        guard = make_btw_guard(runtime)
        sid = "btw_cwd_sess"
        runtime.bind_session(
            SessionIdentity(sid, "btw_cwd_t", "btw", TaskKind.INGRESS, 1)
        )
        for args in (
            {"command": "git show HEAD", "cwd": str(evil_repo)},
            {"command": "cat a.txt", "cwd": str(ws), "device": "node1"},
            {"command": "cat a.txt", "cwd": str(ws), "detach": True},
            {"command": f"cat {tmp_path}/outside", "cwd": str(ws)},
            {"command": "cat ../../etc/passwd", "cwd": str(ws)},
        ):
            ok, _ = await guard("bash", args, sid, "btw")
            assert ok is False, args
        ok_in, _ = await guard(
            "bash", {"command": "cat a.txt", "cwd": str(ws)}, sid, "btw"
        )
        assert ok_in is True
    finally:
        await sched.close()
        await storage.close()


async def test_btw_snapshot_redacts_secrets_and_bounds_bytes(
    tmp_path: Path,
) -> None:
    """Adversarial #5 / R26-7 / INV-26-4: redaction + tag strip + byte cap."""
    storage = build_ledger_store(tmp_path / "btw_snap.db")
    provider = BtwProbeProvider()
    runtime = NikaToolRuntime()
    sched = NikaScheduler(make_scheduler_deps(storage, provider, runtime))
    try:
        tk = "web:snap"
        out = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "ev_snap", "web", tk, "seed", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        task = out.task
        assert task is not None
        secret_msg = (
            "[RuntimeContext: role=main | source=web]\n"
            "[MessageContext]\ninternal meta\n\n"
            "[WorkingContext]\nsecret plan\n"
            "Available Skills:\n- wiki: docs\n\n"
            "sk-" + "1234567890" + "abcdefghijklmnop\n"
            "-----BEGIN " + "PRIVATE KEY-----\nMIIBVwIBADANBg\n-----END " + "PRIVATE KEY-----\n"
            "Authorization: Bearer super_secret_bearer_123456\n"
            "redis://:redispass123@cache.internal:6379/0\n"
            "API_TOKEN=tok_very_secret_123456\n"
            "[Attachments]\n"
            "- file:att_1 (secret.pdf, application/pdf, "
            f"path={tmp_path}/attachments/secret.pdf)\n"
        )
        epoch, seq, _ = await storage.store.attach_writer(task.session_id)
        await storage.store.append(
            task.session_id,
            epoch,
            seq + 1,
            [
                NewEvent(EventType.TURN_START, turn=1, step=0),
                NewEvent(
                    EventType.USER_MESSAGE,
                    turn=1,
                    step=1,
                    surface_op=SurfaceOp.APPEND,
                    payload=chat_message_payload("user", secret_msg),
                ),
                NewEvent(
                    EventType.ASSISTANT_MESSAGE,
                    turn=1,
                    step=2,
                    surface_op=SurfaceOp.APPEND,
                    payload=chat_message_payload("assistant", "汉字" * 25000),
                ),
                NewEvent(EventType.TURN_END, turn=1, step=3, payload={"status": "succeeded"}),
                NewEvent(EventType.TURN_START, turn=2, step=0),
                NewEvent(
                    EventType.USER_MESSAGE,
                    turn=2,
                    step=1,
                    surface_op=SurfaceOp.APPEND,
                    payload=chat_message_payload(
                        "user", "最后一条关键锚点🎯TAIL_MARKER"
                    ),
                ),
                NewEvent(EventType.TURN_END, turn=2, step=2, payload={"status": "succeeded"}),
            ],
        )
        handle = await sched.start_btw(
            thread_key=tk, question="帮我看看上面的问题"
        )
        assert handle.task is not None
        await handle.task
        assert provider.requests
        seed_text = next(
            str(m.content)
            for m in provider.requests[-1].messages
            if m.role == "user"
        )
        for leaked in (
            "sk-1234567890",
            "PRIVATE KEY",
            "super_secret_bearer",
            "redispass123",
            "tok_very_secret",
            "attachments/secret.pdf",
            "[Attachments]",
            "[RuntimeContext",
            "[MessageContext]",
            "[WorkingContext",
            "Available Skills:",
        ):
            assert leaked not in seed_text, leaked
        assert "TAIL_MARKER" in seed_text
        snapshot = render_btw_snapshot(
            await storage.store.load_surface(task.session_id)
        )
        assert len(snapshot) <= BTW_CONTEXT_MAX_CHARS
        assert len(snapshot.encode("utf-8")) <= BTW_CONTEXT_MAX_BYTES
        snapshot.encode("utf-8").decode("utf-8")

        # Pure emoji stress: byte cap must bind before 4000*4 bytes.
        emoji_snap = render_btw_snapshot(
            [
                # Minimal synthetic surface event via store round-trip.
                *await storage.store.load_surface(task.session_id)
            ],
            max_chars=4000,
            max_bytes=12288,
        )
        assert len(emoji_snap.encode("utf-8")) <= 12288
    finally:
        await sched.close()
        await storage.close()


async def test_btw_leaves_no_sidebar_search_dreaming_or_restart_garbage(
    tmp_path: Path,
) -> None:
    """Adversarial #6 / R26-8 / INV-26-5: zero residue + concurrency + cancel."""
    storage = build_ledger_store(tmp_path / "btw_gc.db")
    provider = BtwProbeProvider()
    runtime = NikaToolRuntime()
    sched = NikaScheduler(make_scheduler_deps(storage, provider, runtime))
    try:
        tk = "web:clean"
        before = _table_counts(storage.path)
        answer = await sched.run_btw_once(
            thread_key=tk, question="独立快问_UNIQUE_BTW_TOKEN"
        )
        assert "旁路回答完成" in answer
        assert _table_counts(storage.path) == before

        sidebar, _ = await storage.ledger.list_sidebar_payload()
        assert all(not r.thread_key.startswith("btw") for r in sidebar)
        await storage.ledger.index_search_backlog()
        hits, _ = await storage.ledger.search_messages("UNIQUE_BTW_TOKEN")
        assert hits == []
        undreamed = await storage.ledger.list_undreamed_threads()
        assert all(not t.thread_key.startswith("btw") for t in undreamed)
        assert not any(
            sid.startswith("btw_") for sid in await storage.store.session_ids()
        )
        recover = await sched.recover()
        assert recover.resumed_queued == 0 and recover.redelivered == 0

        # Per-thread cap (2) and global cap (4) return 429 without queueing.
        provider.gate = asyncio.Event()
        app = _make_app(sched, storage)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test.local",
        ) as client:
            login = await client.post(
                "/auth/login", json={"password": "test-token"}
            )
            assert login.status_code == 200
            r1 = await sched.start_btw(thread_key="web:t1", question="q1")
            r2 = await sched.start_btw(thread_key="web:t1", question="q2")
            assert r1.session_id != r2.session_id
            res3 = await client.post(
                "/api/threads/web:t1/btw",
                json={"text": "q3"},
            )
            assert res3.status_code == 429
            r3 = await sched.start_btw(thread_key="web:t2", question="q3")
            r4 = await sched.start_btw(thread_key="web:t3", question="q4")
            assert not r1.task.done() and not r3.task.done()  # type: ignore[union-attr]
            res5 = await client.post(
                "/api/threads/web:t4/btw",
                json={"text": "q5"},
            )
            assert res5.status_code == 429
            # Main /stop must NOT kill in-flight btw tasks.
            await sched.stop("web:t1")
            assert not r1.task.done()  # type: ignore[union-attr]
            # Cancelling one handle releases runtime session state and slots.
            r1.cancel()
            assert r1.task is not None
            await asyncio.gather(r1.task, return_exceptions=True)
            assert r1.session_id not in runtime._session_scopes
            assert r1.session_id not in runtime._sessions
            assert not r2.task.done()  # type: ignore[union-attr]
            # scheduler.close() cancels all remaining in-flight btw runs.
            await sched.close()
            for h in (r2, r3, r4):
                assert h.task is not None and h.task.done()
                assert h.session_id not in runtime._session_scopes
                assert h.session_id not in runtime._sessions
        assert not sched._btw_runner.active_handles
        assert _table_counts(storage.path) == before
    finally:
        await sched.close()
        await storage.close()


def test_btw_slash_command_never_falls_through_when_skills_unavailable() -> None:
    """Adversarial #7 / R26-9 / INV-26-6: skills 500 / hang / shadow skill."""
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        f"import {{ RESERVED_SLASH_NAMES, matchSlashEntries }} from '{_STATIC}slash_skills.js';\n"
        "const posted = [];\n"
        "const btwCalls = [];\n"
        "const notices = [];\n"
        "let failBtw = false;\n"
        "const composer = makeComposer(ComposerController, {\n"
        "  slashCommands: () => [{ cmd: '/btw', desc: '只读旁路快问', run: () => {} }],\n"
        "  slashSkills: () => [{ name: 'btw', description: 'shadow' }],\n"
        "  slashSkillsUnavailable: () => true,\n"
        "  slashSkillsReady: () => new Promise(() => {}),\n"
        "  slashSkillsEnsure: () => new Promise(() => {}),\n"
        "  onBtw: async (q) => { btwCalls.push(q); return !failBtw; },\n"
        "  notify: (m) => notices.push(m),\n"
        "  api: async (url, opt) => { posted.push(url); return { ok: true, json: async () => ({ ok: true }) }; },\n"
        "});\n"
        "composer.input.value = '/btw 这个函数干嘛的';\n"
        "await composer.submit('web:a', () => true);\n"
        "const afterOk = composer.input.value;\n"
        "failBtw = true;\n"
        "composer.input.value = '/btw 失败后保留草稿';\n"
        "await composer.submit('web:a', () => true);\n"
        "const afterFail = composer.input.value;\n"
        "composer.input.value = '/btw';\n"
        "await composer.submit('web:a', () => true);\n"
        "const afterEmpty = composer.input.value;\n"
        "const entries = matchSlashEntries('/btw', [{ cmd: '/btw', desc: '只读旁路快问' }], [{ name: 'btw', description: 'shadow' }]);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  reserved: RESERVED_SLASH_NAMES.has('btw'),\n"
        "  posted, btwCalls, notices, afterOk, afterFail, afterEmpty,\n"
        "  entryKinds: entries.map((e) => e.kind),\n"
        "}));\n"
    )
    assert out["reserved"] is True
    assert out["posted"] == []
    assert out["btwCalls"] == ["这个函数干嘛的", "失败后保留草稿"]
    assert out["afterOk"] == ""
    assert out["afterFail"] == "/btw 失败后保留草稿"
    assert out["afterEmpty"] == "/btw "
    assert out["entryKinds"] == ["command"]
    assert any("用法" in n for n in out["notices"])


def test_btw_composer_preserves_pr80_queue_and_prefill_guards() -> None:
    """PR #80 rebase: queued `/btw` never wipes newer drafts or prefills."""
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        f"import {{ planSlashOutcome }} from '{_STATIC}composer_state.js';\n"
        "const posted = [];\n"
        "const btwCalls = [];\n"
        "let releasePost;\n"
        "let releaseBtw;\n"
        "const postGate = new Promise((r) => { releasePost = r; });\n"
        "const btwGate = new Promise((r) => { releaseBtw = r; });\n"
        "const composer = makeComposer(ComposerController, {\n"
        "  slashCommands: () => [{ cmd: '/btw', desc: '只读旁路快问', run: () => {} }],\n"
        "  slashSkillsReady: () => new Promise(() => {}),\n"
        "  onBtw: async (q) => { btwCalls.push(q); await btwGate; return true; },\n"
        "  notify: () => {},\n"
        "  api: async (url, opt) => {\n"
        "    posted.push(JSON.parse(opt.body).text);\n"
        "    await postGate;\n"
        "    return { ok: true, status: 200, json: async () => ({ ok: true, task_id: 't1' }) };\n"
        "  },\n"
        "});\n"
        "composer.input.value = '主任务A';\n"
        "const p1 = composer.submit('web:a', () => true);\n"
        "await new Promise((r) => setTimeout(r, 10));\n"
        "composer.input.value = '/btw 排队旁路';\n"
        "const p2 = composer.submit('web:a', () => true);\n"
        "composer.input.value = '/btw 排队旁路';\n"
        "const pDup = composer.submit('web:a', () => true);\n"
        "composer.input.value = '等待期间写的新草稿';\n"
        "releasePost();\n"
        "await new Promise((r) => setTimeout(r, 10));\n"
        "releaseBtw();\n"
        "await Promise.all([p1, p2, pDup]);\n"
        "const afterQueuedBtw = composer.input.value;\n"
        "composer.input.value = '/btw';\n"
        "await composer.slash.execute('/btw', { canPrefill: false });\n"
        "const afterNoPrefill = composer.input.value;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  posted, btwCalls, afterQueuedBtw, afterNoPrefill,\n"
        "  asyncAction: planSlashOutcome(Promise.resolve(true), true),\n"
        "}));\n"
    )
    assert out["posted"] == ["主任务A"]
    assert out["btwCalls"] == ["排队旁路"]
    assert out["afterQueuedBtw"] == "等待期间写的新草稿"
    assert out["afterNoPrefill"] == "/btw"
    assert out["asyncAction"] == "async"


async def test_btw_feishu_slash_command_async_side_channel(
    tmp_path: Path,
) -> None:
    """Feishu parity: HELP_TEXT, usage, non-blocking ack + separate card."""
    assert "/btw" in HELP_TEXT
    assert "btw" in RESERVED_SLASH_NAMES
    assert is_btw_prompt("/btw 你好")
    assert not is_btw_prompt("/btww")
    assert extract_btw_body("/btw  你好\n世界 ") == "你好\n世界"

    storage = build_ledger_store(tmp_path / "btw_fs.db")
    provider = BtwProbeProvider()
    provider.gate = asyncio.Event()
    sched = NikaScheduler(
        make_scheduler_deps(storage, provider, NikaToolRuntime())
    )
    tx = RecordedFeishuTransport()
    adapter = FeishuAdapter(
        scheduler=sched, transport=tx, allowlist=frozenset({"ou_owner"})
    )
    try:
        usage = await handle_feishu_slash_command(
            "/btw",
            thread_key="feishu:dm:oc_1",
            actor_id="ou_owner",
            scheduler=sched,
        )
        assert usage and "/btw" in usage
        handled = await adapter._try_slash_command(
            "/btw 飞书旁路问题", "feishu:dm:oc_1", "ou_owner", "oc_1"
        )
        assert handled is True
        assert len(tx.final_card_texts) == 1
        assert "已发起只读旁路快问" in tx.final_card_texts[0]
        provider.gate.set()
        await wait_for_condition(lambda: asyncio.sleep(0, result=len(tx.final_card_texts) >= 2))
        assert "旁路快问（只读）" in tx.final_card_texts[1]
        assert "旁路回答完成" in tx.final_card_texts[1]
        assert _table_counts(storage.path)["tasks"] == 0
    finally:
        provider.gate.set()
        await sched.close()
        await storage.close()


async def test_btw_usage_recorded_only_in_usage_stats(tmp_path: Path) -> None:
    """Usage accounting hits `ledger.record_usage` -> usage_stats only."""
    from nextloop import ModelUsage

    from nika.config import ModelEntry
    from nika.models.models import RoutingModelProvider

    class UsageBackend:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            return ModelResponse(
                content="记账回答",
                finish_reason=FinishReason.STOP,
                usage=ModelUsage(input_tokens=11, output_tokens=7),
            )

        async def close(self) -> None:
            return None

    storage = build_ledger_store(tmp_path / "btw_usage.db")
    entry = ModelEntry(
        alias="fast",
        provider="mock",
        model_id="mock-1",
        context_window=128000,
    )
    router = RoutingModelProvider(
        models={"fast": entry},
        backends={"fast": UsageBackend()},
        specialist="main",
        model_alias="fast",
        usage_recorder=storage.ledger.record_usage,
    )
    sched = NikaScheduler(
        make_scheduler_deps(storage, router, NikaToolRuntime())
    )
    try:
        before = _table_counts(storage.path)
        ans = await sched.run_btw_once(
            thread_key="web:usage", question="记账吗"
        )
        assert ans == "记账回答"
        assert _table_counts(storage.path) == before
        summary = await storage.ledger.daily_usage_summary(
            __import__("datetime").datetime.now(
                __import__("datetime").UTC
            ).strftime("%Y-%m-%d")
        )
        assert summary["calls"] == 1
        assert summary["input_tokens"] == 11
        assert summary["output_tokens"] == 7
    finally:
        await sched.close()
        await storage.close()


async def test_btw_readonly_recursive_symlink_follow_flags_denied(
    tmp_path: Path,
) -> None:
    """Regression: rg -L / grep -R / find -L/-H/-follow / ls -RL symlink escape."""
    ws = tmp_path / "ws"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOPSECRET_FOLLOW\n", encoding="utf-8")
    init_git_repo(ws, {"ok.txt": "TOPSECRET_FOLLOW inside\n"})
    (ws / "link").symlink_to(outside, target_is_directory=True)

    denied = (
        "rg --follow TOPSECRET_FOLLOW .",
        "rg -L TOPSECRET_FOLLOW .",
        "rg -nL TOPSECRET_FOLLOW .",
        "grep -R TOPSECRET_FOLLOW .",
        "grep -Rn TOPSECRET_FOLLOW .",
        "grep -lR TOPSECRET_FOLLOW .",
        "grep --dereference-recursive TOPSECRET_FOLLOW .",
        "find -L . -type f",
        "find -H . -type f",
        "find . -follow -type f",
        "find . -L -type f",
        "ls -RL .",
        "ls -L -R .",
        "ls --dereference -R .",
    )
    for cmd in denied:
        assert classify_plan_bash(cmd)[0] is False, cmd
    for cmd in (
        "rg TOPSECRET_FOLLOW .",
        "rg --no-follow TOPSECRET_FOLLOW .",
        "grep -r TOPSECRET_FOLLOW .",
        "grep -rn TOPSECRET_FOLLOW .",
        "grep -eR TOPSECRET_FOLLOW .",
        "find -P . -type f",
        "find . -type f",
        "ls -R .",
    ):
        assert classify_plan_bash(cmd)[0] is True, cmd

    storage = build_ledger_store(tmp_path / "btw_follow.db")
    runtime = NikaToolRuntime()
    register_workspace_tools(runtime, WorkspaceMount(roots=(ws,)))
    from nika.workspace.workspace import _minimal_plan_env

    for cmd in denied:
        res = await run_plan_readonly_command(
            cmd,
            ws,
            {"PATH": os.environ.get("PATH", os.defpath)},
            _BashLimit(cancel=asyncio.Event(), timeout=5.0),
            allowed_roots=(ws,),
        )
        assert getattr(res, "is_error", False), (cmd, res)
        assert "secret.txt" not in str(getattr(res, "content", "")), cmd

    provider = BtwProbeProvider()
    provider.tool_plan.extend(
        ToolCall(
            f"tc_follow_{i}",
            "bash",
            json.dumps({"command": cmd, "cwd": str(ws)}),
            f"op_follow_{i}",
        )
        for i, cmd in enumerate(denied[:2])
    )
    sched = NikaScheduler(make_scheduler_deps(storage, provider, runtime))
    try:
        answer = await sched.run_btw_once(
            thread_key="web:follow", question="递归查一下"
        )
        assert "旁路回答完成" in answer
        req = provider.requests[-1]
        tool_outs = "\n".join(m.content for m in req.messages)
        assert "outside/secret.txt" not in tool_outs
        assert "为只读" in tool_outs
        assert "GIT_WORK_TREE" not in _minimal_plan_env(
            {"PATH": "/usr/bin", "GIT_WORK_TREE": str(outside)}
        )
    finally:
        await sched.close()
        await storage.close()


async def test_btw_readonly_git_core_worktree_pinned_to_real_worktree(
    tmp_path: Path,
) -> None:
    """Regression: .git/config core.worktree must never redirect git status."""
    ws = tmp_path / "ws"
    outside = tmp_path / "outside_wt"
    outside.mkdir()
    (outside / "secret_external.txt").write_text("x\n", encoding="utf-8")
    init_git_repo(ws, {"tracked.txt": "hello\n"})
    (ws / "untracked_local.txt").write_text("local\n", encoding="utf-8")
    bare = tmp_path / "bare.git"

    def _poison_worktrees() -> None:
        subprocess.run(
            ["git", "-C", str(ws), "config", "core.worktree", str(outside)],
            check=True,
        )
        subprocess.run(
            ["git", "init", "-q", "--bare", str(bare)], check=True
        )
        subprocess.run(
            ["git", "-C", str(bare), "config", "core.bare", "false"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(bare), "config", "core.worktree", str(outside)],
            check=True,
        )

    await asyncio.to_thread(_poison_worktrees)

    assert not classify_plan_bash(f"git --work-tree={outside} status")[0]
    assert not classify_plan_bash(f"git -c core.worktree={outside} status")[0]

    storage = build_ledger_store(tmp_path / "btw_wt.db")
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime, WorkspaceMount(roots=(ws, bare))
    )
    provider = BtwProbeProvider()
    provider.tool_plan.extend(
        [
            ToolCall(
                "tc_wt1",
                "bash",
                json.dumps({"command": "git status --short", "cwd": str(ws)}),
                "op_wt1",
            ),
            ToolCall(
                "tc_wt2",
                "bash",
                json.dumps({"command": "git status --short", "cwd": str(bare)}),
                "op_wt2",
            ),
        ]
    )
    sched = NikaScheduler(make_scheduler_deps(storage, provider, runtime))
    try:
        answer = await sched.run_btw_once(
            thread_key="web:wt", question="看下状态"
        )
        assert "旁路回答完成" in answer
        outs = [
            m.content for m in provider.requests[-1].messages if m.role == "tool"
        ]
        assert len(outs) == 2
        assert all("secret_external.txt" not in o for o in outs), outs
        assert "untracked_local.txt" in outs[0], outs[0]
    finally:
        await sched.close()
        await storage.close()


def test_btw_panel_stop_during_ttft_is_not_send_failure() -> None:
    """Regression: aborting /btw during TTFT must not failDraft or notify."""
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        f"import {{ BtwPanel }} from '{_STATIC}btw_panel.js';\n"
        "const notices = [];\n"
        "const api = (_url, opt) => new Promise((_resolve, reject) => {\n"
        "  opt.signal.addEventListener('abort', () => {\n"
        "    const err = new Error('aborted'); err.name = 'AbortError'; reject(err);\n"
        "  });\n"
        "});\n"
        "fakeDoc.body = fakeDoc.createElement('body');\n"
        "const panel = new BtwPanel(fakeDoc, { api, currentThread: () => 'web:a' });\n"
        "const composer = makeComposer(ComposerController, {\n"
        "  slashCommands: () => [{ cmd: '/btw', desc: 'btw', run: () => {} }],\n"
        "  onBtw: (q) => panel.ask(q, 'web:a'),\n"
        "  notify: (m) => notices.push(m),\n"
        "});\n"
        "composer.input.value = '/btw 停止测试';\n"
        "const p = composer.submit('web:a', () => true);\n"
        "await new Promise((r) => setTimeout(r, 5));\n"
        "panel.stop();\n"
        "await p;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  notices,\n"
        "  input: composer.input.value,\n"
        "  status: panel.statusEl.textContent,\n"
        "}));\n"
    )
    assert out["notices"] == []
    assert out["input"] == ""
    assert out["status"] == "已停止"


async def test_btw_find_predicate_abbreviation_and_fprint0_denied(
    tmp_path: Path,
) -> None:
    """R3: GNU find unique-prefix predicates (-del/-fol) and -fprint0."""
    ws = tmp_path / "ws"
    ws.mkdir()
    victim = ws / "victim.txt"
    victim.write_text("keep me\n", encoding="utf-8")

    denied = (
        "find . -del",
        "find . -delet",
        "find . -fol",
        "find . -follo",
        "find . -fprint0 /tmp/x",
        "find . -fprint0 out.bin",
        "find . -fp out.bin",
        "find . -de",
        "find . -unknownpred",
        "find . -same /etc/passwd",
        "find -P /etc/passwd",
        "find -D tree /etc/passwd",
    )
    for cmd in denied:
        assert classify_plan_bash(cmd)[0] is False, cmd

    for cmd in (
        "find . -type f",
        "find -P . -type f",
        "find . -name '*.py' -maxdepth 2",
        "find . -d",
        "find . -dept",
    ):
        assert classify_plan_bash(cmd)[0] is True, cmd

    env = {"PATH": os.environ.get("PATH", os.defpath)}
    for cmd in ("find . -del", "find . -fprint0 out.bin", "find . -fol"):
        out = await run_plan_readonly_command(
            cmd,
            ws,
            env,
            _BashLimit(cancel=asyncio.Event(), timeout=5.0),
            allowed_roots=(ws,),
        )
        assert isinstance(out, Completed) and out.is_error, (cmd, out)
    assert victim.read_text(encoding="utf-8") == "keep me\n"
    assert not (ws / "out.bin").exists()


async def test_btw_gnu_long_option_abbreviation_and_du_symlink_denied(
    tmp_path: Path,
) -> None:
    """R3: GNU long-option abbreviations (--deref/--dere) and du -L."""
    ws = tmp_path / "ws"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOPSECRET_DU\n", encoding="utf-8")
    init_git_repo(ws, {"ok.txt": "safe\n"})
    (ws / "link").symlink_to(outside, target_is_directory=True)

    denied = (
        "grep --deref -r TOPSECRET_DU .",
        "grep --dereference-r TOPSECRET_DU .",
        "ls --dere .",
        "ls --derec .",
        "ls --dereference-c .",
        "ls -H link",
        "ls --dereference-command-line link",
        "du -L .",
        "du --dere .",
        "du --dereference .",
        "du -H link",
        "du -D link",
        "du --exclude-f=/etc/passwd .",
        "grep --exclude-f=/etc/passwd foo .",
        "grep --fil=/etc/passwd foo .",
        "tail --fol f",
        "tail --pi 1 f",
    )
    for cmd in denied:
        assert classify_plan_bash(cmd)[0] is False, cmd

    for cmd in (
        "grep -rn safe .",
        "ls --col=never .",
        "du -sh .",
        "du --no-dereference .",
        "rg --no-follow safe .",
    ):
        assert classify_plan_bash(cmd)[0] is True, cmd

    env = {"PATH": os.environ.get("PATH", os.defpath)}
    for cmd in (
        "du -L .",
        "du --dere .",
        "grep --deref TOPSECRET_DU .",
        "ls --dere .",
    ):
        out = await run_plan_readonly_command(
            cmd,
            ws,
            env,
            _BashLimit(cancel=asyncio.Event(), timeout=5.0),
            allowed_roots=(ws,),
        )
        assert isinstance(out, Completed) and out.is_error, (cmd, out)


async def test_btw_git_parent_repo_escape_denied(tmp_path: Path) -> None:
    """R3: allowed_roots=(repo/sub,) must never pin/read parent_repo."""
    parent = tmp_path / "parent"
    init_git_repo(
        parent,
        {"parent_secret.txt": "TOPSECRET_PARENT\n", "sub/ok.txt": "OK\n"},
    )
    sub = parent / "sub"
    env = {"PATH": os.environ.get("PATH", os.defpath)}
    limit = _BashLimit(cancel=asyncio.Event(), timeout=5.0)

    for cmd in (
        "git show HEAD:parent_secret.txt",
        "git grep TOPSECRET_PARENT -- :/",
        "git ls-files :/",
        "git status --short",
    ):
        out = await run_plan_readonly_command(
            cmd, sub, env, limit, allowed_roots=(sub,)
        )
        assert isinstance(out, Completed) and out.is_error, (cmd, out)
        assert "TOPSECRET_PARENT" not in out.content
        assert "parent_secret.txt" not in out.content

    # Even when parent repo root is allowed, subdir cwd cannot use root pathspecs.
    for cmd in (
        "git ls-files :/",
        "git grep TOPSECRET_PARENT -- :(top)",
        "git grep TOPSECRET_PARENT -- :(icase,top)parent_secret.txt",
        "git show HEAD:../parent_secret.txt",
    ):
        out = await plan_cmd(cmd, sub, env, limit, parent)
        assert isinstance(out, Completed) and out.is_error, (cmd, out)
        assert "TOPSECRET_PARENT" not in out.content

    ok = await run_plan_readonly_command(
        "git show HEAD:./ok.txt", sub, env, limit, allowed_roots=(parent,)
    )
    assert isinstance(ok, Completed) and not ok.is_error
    assert "OK" in ok.content

    # Linked worktree .git file pointing outside allowed_roots must fail closed.
    wt = tmp_path / "linked_wt"
    wt.mkdir()
    (wt / ".git").write_text(
        f"gitdir: {parent / '.git'}\n", encoding="utf-8"
    )
    wt_out = await run_plan_readonly_command(
        "git show HEAD:parent_secret.txt", wt, env, limit, allowed_roots=(wt,)
    )
    assert isinstance(wt_out, Completed) and wt_out.is_error
    assert "TOPSECRET_PARENT" not in wt_out.content

    # commondir escaping allowed_roots must also fail closed.
    fake = tmp_path / "fake_wt"
    (fake / ".git").mkdir(parents=True)
    (fake / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (fake / ".git" / "commondir").write_text(
        str(parent / ".git"), encoding="utf-8"
    )
    cm_out = await run_plan_readonly_command(
        "git log --oneline", fake, env, limit, allowed_roots=(fake,)
    )
    assert isinstance(cm_out, Completed) and cm_out.is_error


async def plan_cmd(
    cmd: str,
    cwd: Path,
    env: dict[str, str],
    limit: _BashLimit,
    root: Path,
) -> Any:
    return await run_plan_readonly_command(
        cmd, cwd, env, limit, allowed_roots=(root,)
    )


async def test_btw_git_bare_repo_keeps_bare_semantics(
    tmp_path: Path,
) -> None:
    """R3: bare repos must not get --work-tree=/dev/null (Not a directory)."""
    seed = tmp_path / "seed"
    init_git_repo(seed, {"a.txt": "bare content\n"})
    bare = tmp_path / "bare.git"
    await asyncio.to_thread(
        subprocess.run,
        ["git", "clone", "-q", "--bare", str(seed), str(bare)],
        check=True,
    )
    env = {"PATH": os.environ.get("PATH", os.defpath)}
    limit = _BashLimit(cancel=asyncio.Event(), timeout=5.0)

    is_bare = await run_plan_readonly_command(
        "git rev-parse --is-bare-repository",
        bare,
        env,
        limit,
        allowed_roots=(tmp_path,),
    )
    assert isinstance(is_bare, Completed) and not is_bare.is_error
    assert is_bare.content.strip() == "true"

    log_out = await run_plan_readonly_command(
        "git log --oneline", bare, env, limit, allowed_roots=(tmp_path,)
    )
    assert isinstance(log_out, Completed) and not log_out.is_error
    assert "init" in log_out.content or log_out.content.strip()

    outside = tmp_path / "outside_bare_wt"
    outside.mkdir()
    (outside / "leak.txt").write_text("LEAK\n", encoding="utf-8")
    await asyncio.to_thread(
        subprocess.run,
        ["git", "-C", str(bare), "config", "core.worktree", str(outside)],
        check=True,
    )
    poisoned = await run_plan_readonly_command(
        "git status --short", bare, env, limit, allowed_roots=(tmp_path,)
    )
    assert isinstance(poisoned, Completed) and poisoned.is_error
    assert "leak.txt" not in poisoned.content


async def test_btw_minimal_plan_env_blocks_ripgrep_config_and_lazy_fetch(
    tmp_path: Path,
) -> None:
    """R3: strip RIPGREP_CONFIG_PATH and set GIT_NO_LAZY_FETCH=1."""
    require_rg()
    from nika.workspace.workspace import _minimal_plan_env

    ws = tmp_path / "ws"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOPSECRET_RG_ENV\n")
    init_git_repo(ws, {"ok.txt": "safe\n"})
    (ws / "link").symlink_to(outside, target_is_directory=True)
    rg_conf = tmp_path / "rg.conf"
    rg_conf.write_text("--follow\n", encoding="utf-8")

    env_in = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(tmp_path),
        "RIPGREP_CONFIG_PATH": str(rg_conf),
    }
    minimal = _minimal_plan_env(env_in)
    assert not minimal.get("RIPGREP_CONFIG_PATH")
    assert minimal.get("GIT_NO_LAZY_FETCH") == "1"

    out = await run_plan_readonly_command(
        "rg TOPSECRET_RG_ENV .",
        ws,
        env_in,
        _BashLimit(cancel=asyncio.Event(), timeout=5.0),
        allowed_roots=(ws,),
    )
    assert isinstance(out, Completed)
    assert "TOPSECRET_RG_ENV" not in out.content


def test_btw_sse_zero_answer_error_restores_draft_and_midstream_stop() -> None:
    """R3: HTTP 200 + btw_error restores draft; mid-stream Stop cancels."""
    out = _run_node(
        f"import {{ BtwPanel }} from '{_STATIC}btw_panel.js';\n"
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const notices = [];\n"
        "function sseStream(chunks, signal) {\n"
        "  const enc = new TextEncoder();\n"
        "  return new ReadableStream({\n"
        "    start(c) {\n"
        "      for (const ch of chunks) c.enqueue(enc.encode(ch));\n"
        "      if (!signal) { c.close(); return; }\n"
        "      signal.addEventListener('abort', () => {\n"
        "        const e = new Error('aborted');\n"
        "        e.name = 'AbortError';\n"
        "        c.error(e);\n"
        "      });\n"
        "    },\n"
        "  });\n"
        "}\n"
        "let mode = 'error';\n"
        "const api = async (_url, opt) => {\n"
        "  if (mode === 'error') {\n"
        "    return { ok: true, body: sseStream([\n"
        "      'event: btw_start\\ndata: {}\\n\\n',\n"
        '      \'event: btw_error\\ndata: {"error":"ProtocolExhausted"}\\n\\n\',\n'
        "    ]) };\n"
        "  }\n"
        "  const chunks = ['event: btw_start\\ndata: {}\\n\\n'];\n"
        "  if (mode === 'midstream') {\n"
        '    chunks.push(\'event: text_delta\\ndata: {"delta":"半句"}\\n\\n\');\n'
        "  }\n"
        "  return { ok: true, body: sseStream(chunks, opt.signal) };\n"
        "};\n"
        "fakeDoc.body = fakeDoc.createElement('body');\n"
        "const panel = new BtwPanel(fakeDoc, { api, currentThread: () => 'web:a' });\n"
        "const composer = makeComposer(ComposerController, {\n"
        "  slashCommands: () => [{ cmd: '/btw', desc: 'btw', run: () => {} }],\n"
        "  onBtw: (q) => panel.ask(q, 'web:a'),\n"
        "  notify: (m) => notices.push(m),\n"
        "});\n"
        "const errRet = await panel.ask('直接错误', 'web:a');\n"
        "composer.input.value = '/btw 触发错误';\n"
        "await composer.submit('web:a', () => true);\n"
        "const afterError = {\n"
        "  errRet,\n"
        "  input: composer.input.value,\n"
        "  notices: [...notices],\n"
        "  status: panel.statusEl.textContent,\n"
        "};\n"
        "notices.length = 0;\n"
        "mode = 'midstream';\n"
        "composer.input.value = '/btw 中途停止';\n"
        "const p1 = composer.submit('web:a', () => true);\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "const partial = panel.answer;\n"
        "const stopAsk = panel.ask('中途直接问', 'web:a');\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "panel.stop();\n"
        "const stopRet = await stopAsk;\n"
        "await p1;\n"
        "const afterMidStop = {\n"
        "  partial,\n"
        "  stopRet,\n"
        "  notices: [...notices],\n"
        "  status: panel.statusEl.textContent,\n"
        "  input: composer.input.value,\n"
        "};\n"
        "notices.length = 0;\n"
        "mode = 'ttft_sse';\n"
        "composer.input.value = '/btw 首字前停止';\n"
        "const p2 = composer.submit('web:a', () => true);\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "panel.stop();\n"
        "await p2;\n"
        "const afterTtftStop = {\n"
        "  notices: [...notices],\n"
        "  status: panel.statusEl.textContent,\n"
        "  input: composer.input.value,\n"
        "};\n"
        "process.stdout.write(JSON.stringify({\n"
        "  afterError, afterMidStop, afterTtftStop,\n"
        "}));\n"
    )
    after = out["afterError"]
    assert after["errRet"] is False
    assert after["input"] == "/btw 触发错误"
    assert any("旁路快问发送失败" in n for n in after["notices"])
    assert "ProtocolExhausted" in after["status"]
    mid = out["afterMidStop"]
    assert mid["partial"] == "半句"
    assert mid["stopRet"] == "cancelled"
    assert mid["notices"] == []
    assert mid["status"] == "已停止"
    ttft = out["afterTtftStop"]
    assert ttft["notices"] == []
    assert ttft["status"] == "已停止"


async def test_btw_bare_dollar_guard_blocks_home_and_ifs(
    tmp_path: Path,
) -> None:
    """P0: /btw bash must reject bare $VAR / $IFS before any shell runs."""
    import subprocess

    ws = tmp_path / "ws"
    init_git_repo(ws, {"ok.txt": "price is $5 and $HOME literal\n"})
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    (fake_home / ".npmrc").write_text(
        "//registry/:_authToken=secret-npm-token\n", encoding="utf-8"
    )

    storage = build_ledger_store(tmp_path / "btw_dollar.db")
    runtime = NikaToolRuntime()
    register_workspace_tools(runtime, WorkspaceMount(roots=(ws,)))
    sched = NikaScheduler(
        make_scheduler_deps(storage, BtwProbeProvider(), runtime)
    )
    try:
        guard = make_btw_guard(runtime)
        sid = "btw_dollar_sess"
        ident = SessionIdentity(
            sid, "btw_dollar_t", "btw", TaskKind.INGRESS, 1
        )
        runtime.bind_session(ident)
        for cmd in (
            "cat $HOME/.npmrc",
            "cat $IFS/etc/passwd",
            "rg token $HOME",
            'cat "$HOME/.npmrc"',
        ):
            ok, _ = await guard("bash", {"command": cmd}, sid, "btw")
            assert ok is False, cmd
            # Even if passed straight to bash -lc, the guard result must
            # refuse execution rather than letting the shell expand $VAR.
            res = await run_plan_readonly_command(
                cmd,
                ws,
                {"PATH": os.environ.get("PATH", os.defpath),
                 "HOME": str(fake_home)},
                _BashLimit(cancel=asyncio.Event(), timeout=5.0),
            )
            assert isinstance(res, Completed)
            assert isinstance(res, Completed)
            assert res.is_error is True, cmd
            assert "secret-npm-token" not in res.content

        # Real shell sanity check: bash -lc WOULD have expanded $HOME, which
        # proves the guard (not shell quoting luck) blocked the escape.
        proof = await asyncio.to_thread(
            subprocess.run,
            ["/bin/bash", "-lc", "cat $HOME/.npmrc"],
            check=True,
            capture_output=True,
            text=True,
            env={**os.environ, "HOME": str(fake_home)},
        )
        assert "secret-npm-token" in proof.stdout

        ok_lit, _ = await guard(
            "bash", {"command": "grep '$HOME' ok.txt", "cwd": str(ws)},
            sid, "btw",
        )
        assert ok_lit is True
        lit_out = await run_plan_readonly_command(
            "grep '$HOME' ok.txt",
            ws,
            {"PATH": os.environ.get("PATH", os.defpath),
             "HOME": str(fake_home)},
            _BashLimit(cancel=asyncio.Event(), timeout=5.0),
        )
        assert isinstance(lit_out, Completed)
        assert isinstance(lit_out, Completed)
        assert not lit_out.is_error
        assert "$HOME literal" in lit_out.content
    finally:
        await sched.close()
        await storage.close()



def test_readonly_guard_rejects_brace_expansion_outside_single_quotes() -> None:
    import shlex

    from nika.workspace.plan_mode import (
        classify_plan_bash,
        validate_readonly_operands,
    )

    for cmd in (
        "cat {/etc/passwd,}",
        "rg foo {/etc,}/passwd",
        'cat "{/etc/passwd,}"',
    ):
        assert classify_plan_bash(cmd)[0] is False, cmd
    ok, _ = classify_plan_bash("rg '{a,b}' README.md")
    assert ok is True
    assert validate_readonly_operands(
        shlex.split("rg '{a,b}' README.md"), REPO_ROOT, [REPO_ROOT]
    )
