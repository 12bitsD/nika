"""Per-session parallel scheduling and per-card coder worktree isolation."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

from nextloop import (
    CandidateRequest,
    Completed,
    FinishReason,
    ModelResponse,
    ToolCall,
    ToolContext,
)

from nika.contracts import (
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    SessionIdentity,
    SpecialistId,
    TaskKind,
)
from nika.core.tools import NikaToolRuntime
from nika.runtime.delivery import SchedulerDeps
from nika.runtime.scheduler import NikaScheduler
from nika.storage.ledger_records import ChildTaskSpec, ThreadRecord
from nika.workspace.workspace import WorkspaceMount, register_workspace_tools
from nika.workspace.worktrees import (
    WorktreeError,
    WorktreeManager,
    register_worktree_tools,
)
from tests.support import (
    RecordedFeishuTransport,
    build_ledger_store,
    load_integration_packs,
    make_scheduler_deps,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _make_repo(root: Path) -> Path:
    repo = root / "demo_repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "other.py").write_text("OTHER = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    (repo / ".venv").mkdir()
    (repo / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (repo / "local.yaml").write_text("debug: true\n", encoding="utf-8")
    (root / "outside_secret.txt").write_text("nope\n", encoding="utf-8")
    (repo / ".gitignore").write_text(".venv/\n.env\nlocal.yaml\n.worktreeinclude\n", encoding="utf-8")
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "gitignore")
    (repo / ".worktreeinclude").write_text(
        "local.yaml\n../outside_secret.txt\n.git/config\n",
        encoding="utf-8",
    )
    return repo


def _thread(tk: str, workspace: Path | None, title: str = "") -> ThreadRecord:
    return ThreadRecord(
        thread_key=tk,
        source="web",
        workspace=str(workspace) if workspace else None,
        active_task_id=None,
        last_session_id=None,
        last_specialist=None,
        last_task_id=None,
        archived_at=None,
        dreamed_at=None,
        exported_at=None,
        purged_at=None,
        last_output_seq=0,
        updated_at="",
        custom_title=title,
    )


def _ctx(session_id: str) -> ToolContext:
    return ToolContext(
        session_id=session_id,
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )


async def test_two_cards_run_same_specialist_concurrently(
    tmp_path: Path,
) -> None:
    """Card A holding coder must not block Card B's coder session."""
    storage = build_ledger_store(tmp_path / "parallel.db")
    both_running = asyncio.Event()
    release = asyncio.Event()
    active = 0
    max_active = 0

    class _ParallelProvider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            nonlocal active, max_active
            del attempt, cancel
            sys_p = request.messages[0].content or ""
            if "coder" not in sys_p:
                return ModelResponse(content="ok", finish_reason=FinishReason.STOP)
            active += 1
            max_active = max(max_active, active)
            if active >= 2:
                both_running.set()
            try:
                await asyncio.wait_for(both_running.wait(), timeout=2.0)
                await release.wait()
            finally:
                active -= 1
            return ModelResponse(
                content="done", finish_reason=FinishReason.STOP
            )

    sched = NikaScheduler(make_scheduler_deps(storage, _ParallelProvider(), NikaToolRuntime()))
    try:
        for idx in (1, 2):
            await sched.ingest(
                IngressEnvelope(
                    event_id=f"ev_par_{idx}",
                    source="web",
                    thread_key=f"web:card_{idx}",
                    prompt=f"job {idx}",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    requested_specialist="coder",
                )
            )
        await asyncio.wait_for(both_running.wait(), timeout=2.0)
        assert max_active == 2
        release.set()
        await asyncio.wait_for(sched.drain(), timeout=3.0)
    finally:
        release.set()
        await sched.close()
        await storage.close()


async def test_worktree_bootstrap_and_card_isolation(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    home = tmp_path / "nika_home"
    mgr = WorktreeManager(home, workspace_roots=(tmp_path,))
    try:
        t1 = _thread("web:card_1", repo, title="First Title")
        info1 = await mgr.ensure(thread_key=t1.thread_key, thread=t1)
        assert info1 is not None
        assert info1.path.is_dir()
        assert info1.path != repo
        assert (info1.path / ".venv").is_symlink()
        assert (info1.path / ".env").read_text(encoding="utf-8") == "SECRET=1\n"
        assert (info1.path / "local.yaml").is_file()
        assert not (info1.path / "outside_secret.txt").exists()
        assert not (info1.path / ".git").is_dir()

        # Renaming the card keeps the same worktree & branch.
        renamed = _thread("web:card_1", repo, title="Renamed Card")
        info1_again = await mgr.ensure(thread_key=renamed.thread_key, thread=renamed)
        assert info1_again is not None
        assert info1_again.path == info1.path
        assert info1_again.branch == info1.branch

        t2 = _thread("web:card_2", repo)
        info2 = await mgr.ensure(thread_key=t2.thread_key, thread=t2)
        assert info2 is not None and info2.path != info1.path

        # No workspace or non-git workspace falls back cleanly.
        assert await mgr.ensure(thread_key="web:nows", thread=_thread("web:nows", None)) is None
        plain = tmp_path / "plain_dir"
        plain.mkdir()
        assert (
            await mgr.ensure(
                thread_key="web:plain", thread=_thread("web:plain", plain)
            )
            is None
        )
    finally:
        pass


async def test_workspace_guards_redirect_writes_and_bash_cwd(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path)
    mgr = WorktreeManager(tmp_path / "home", workspace_roots=(tmp_path,))
    runtime = NikaToolRuntime()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(tmp_path,), scratch_roots=(scratch, mgr.root)),
    )
    register_worktree_tools(runtime, mgr)
    sid = "sess_coder_1"
    from nika.contracts import SessionIdentity
    runtime.bind_session(SessionIdentity(session_id=sid, task_id="t1", specialist=SpecialistId.CODER, kind=TaskKind.INGRESS))
    try:
        info = await mgr.ensure("web:guard", _thread("web:guard", repo), session_id=sid)
        assert info is not None
        blocked = await runtime.invoke_direct(
            "write",
            {"path": str(repo / "app.py"), "content": "VALUE = 2\n"},
            session_id=sid,
        )
        assert isinstance(blocked, Completed) and blocked.is_error
        assert str(info.path) in (blocked.content or "")
        assert (repo / "app.py").read_text(encoding="utf-8") == "VALUE = 1\n"

        rel_write = await runtime.invoke_direct(
            "write",
        {"path": "new_mod.py", "content": "X = 1\n"},
        session_id=sid,
        )
        assert not rel_write.is_error
        assert (info.path / "new_mod.py").is_file()
        assert not (repo / "new_mod.py").exists()

        bash_out = await runtime.invoke_direct("bash", {"command": "pwd"}, session_id=sid)
        assert not bash_out.is_error
        assert (bash_out.content or "").strip().endswith(info.path.name)
    finally:
        pass


async def test_worktree_status_apply_discard_and_conflicts(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path)
    mgr = WorktreeManager(tmp_path / "home", workspace_roots=(tmp_path,))
    tk = "web:apply_card"
    th = _thread(tk, repo)
    try:
        info = await mgr.ensure(thread_key=tk, thread=th)
        assert info is not None
        (info.path / "app.py").write_text("VALUE = 2\n", encoding="utf-8")

        status = await mgr.control("status", thread_key=tk, thread=th)
        assert "app.py" in status

        # Dirty worktree refuses non-force discard.
        try:
            await mgr.control("discard", thread_key=tk, thread=th)
            raise AssertionError("expected dirty discard to fail")
        except WorktreeError as exc:
            assert "force=true" in str(exc)

        # Dirty conflicting file in main refuses apply and stays untouched.
        (repo / "app.py").write_text("LOCAL_WIP = 99\n", encoding="utf-8")
        try:
            await mgr.control("apply", thread_key=tk, thread=th)
            raise AssertionError("expected dirty-main apply to fail")
        except WorktreeError as exc:
            assert "app.py" in str(exc)
        assert (repo / "app.py").read_text(encoding="utf-8") == "LOCAL_WIP = 99\n"

        # Clean non-overlapping committed change in main merges via 3-way merge.
        _git(repo, "checkout", "--", "app.py")
        (repo / "other.py").write_text("OTHER = 2\n", encoding="utf-8")
        _git(repo, "add", "other.py")
        _git(repo, "commit", "-m", "advance main other.py")

        applied = await mgr.control("apply", thread_key=tk, thread=th)
        assert "已合入主仓" in applied
        assert (repo / "app.py").read_text(encoding="utf-8") == "VALUE = 2\n"
        assert (repo / "other.py").read_text(encoding="utf-8") == "OTHER = 2\n"

        after = await mgr.control("status", thread_key=tk, thread=th)
        assert "无待合入改动" in after

        # Clean discard succeeds without force and removes worktree + branch.
        discarded = await mgr.control("discard", thread_key=tk, thread=th)
        assert "已清理" in discarded or info.path.exists() is False
        assert not info.path.exists()
    finally:
        pass


async def test_apply_aborts_cleanly_on_git_merge_conflict(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path)
    mgr = WorktreeManager(tmp_path / "home", workspace_roots=(tmp_path,))
    tk = "web:conflict_card"
    th = _thread(tk, repo)
    try:
        info = await mgr.ensure(thread_key=tk, thread=th)
        assert info is not None
        (info.path / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        _git(info.path, "add", "app.py")
        _git(info.path, "commit", "-m", "wt change")

        (repo / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
        _git(repo, "add", "app.py")
        _git(repo, "commit", "-m", "main conflicting change")
        main_head = _git(repo, "rev-parse", "HEAD")

        try:
            await mgr.control("apply", thread_key=tk, thread=th)
            raise AssertionError("expected merge conflict")
        except WorktreeError as exc:
            assert "冲突" in str(exc)
        assert _git(repo, "rev-parse", "HEAD") == main_head
        assert (repo / "app.py").read_text(encoding="utf-8") == "VALUE = 3\n"
        assert _git(repo, "status", "--porcelain") == ""

        removed = await mgr.control("discard", thread_key=tk, thread=th, force=True)
        assert "已清理" in removed
        assert not info.path.exists()
    finally:
        pass


async def test_scheduler_injects_worktree_context_and_receipt(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path)
    home = tmp_path / "home"
    mgr = WorktreeManager(home, workspace_roots=(tmp_path,))
    storage = build_ledger_store(tmp_path / "wt_sched.db")
    runtime = NikaToolRuntime()
    register_worktree_tools(runtime, mgr)
    prompts: list[str] = []

    class _CoderProvider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            text = "\n".join(m.content or "" for m in request.messages)
            prompts.append(text)
            info = mgr.session_info("unused")
            del info
            # Find bound session worktree and write inside it.
            for wt in home.glob("worktrees/*"):
                (wt / "feature.py").write_text("F = 1\n", encoding="utf-8")
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "call_done",
                        "report_task",
                        json.dumps({"status": "done", "summary": "edited feature.py"}),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )

    sched = NikaScheduler(
        SchedulerDeps(
            ledger=storage.ledger,
            store=storage.store,
            provider=_CoderProvider(),
            runtime=runtime,
            packs=load_integration_packs(runtime),
            feishu_transport=RecordedFeishuTransport(),
            worktrees=mgr,
        )
    )
    try:
        await sched.ingest(
            IngressEnvelope(
                event_id="ev_wt_1",
                source="web",
                thread_key="web:wt_card",
                prompt="add feature.py",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                requested_specialist="coder",
            )
        )
        await storage.ledger.set_thread_workspace("web:wt_card", str(repo))
        await asyncio.wait_for(sched.drain(), timeout=5.0)
        # Re-ingest now that workspace is bound to verify worktree injection.
        await sched.ingest(
            IngressEnvelope(
                event_id="ev_wt_2",
                source="web",
                thread_key="web:wt_card",
                prompt="add feature.py again",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                requested_specialist="coder",
            )
        )
        await asyncio.wait_for(sched.drain(), timeout=5.0)
        assert any("[WorktreeContext]" in p for p in prompts)
        assert not (repo / "feature.py").exists()
    finally:
        await sched.close()
        await storage.close()


async def test_review_fixes_bootstrap_globs_and_ff_apply_base(
    tmp_path: Path,
) -> None:
    """Round-1 review: .env.* + glob include, status diffstat, ff-apply base sync."""
    repo = _make_repo(tmp_path)
    (repo / ".env.local").write_text("LOCAL=1\n", encoding="utf-8")
    (repo / ".gitignore").write_text(
        (repo / ".gitignore").read_text(encoding="utf-8") + ".env.*\nconf.d/\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".gitignore")
    _git(repo, "commit", "-m", "ignore env.* and conf.d")
    conf = repo / "conf.d"
    conf.mkdir()
    (conf / "a.toml").write_text("a = 1\n", encoding="utf-8")
    (conf / "b.txt").write_text("skip\n", encoding="utf-8")
    (repo / ".worktreeinclude").write_text("conf.d/*.toml\n", encoding="utf-8")

    mgr = WorktreeManager(tmp_path / "home", workspace_roots=(tmp_path,))
    tk = "web:ff_card"
    th = _thread(tk, repo)
    # status before any coder turn must NOT create a worktree or copy .env.
    pre = await mgr.control("status", thread_key=tk, thread=th)
    assert "尚未创建" in pre
    assert list(mgr.root.glob("*")) == [] if mgr.root.exists() else True

    info = await mgr.ensure(tk, th, session_id="sess_ff")
    assert info is not None
    assert (info.path / ".env.local").read_text(encoding="utf-8") == "LOCAL=1\n"
    assert (info.path / "conf.d" / "a.toml").is_file()
    assert not (info.path / "conf.d" / "b.txt").exists()

    (info.path / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
    status = await mgr.control("status", thread_key=tk, thread=th)
    assert "diffstat vs base:" in status and "app.py" in status

    applied = await mgr.control("apply", thread_key=tk, thread=th)
    assert "fast-forward" in applied
    after = await mgr.control("status", thread_key=tk, thread=th)
    assert "无待合入改动" in after
    assert await mgr.receipt_for_session("sess_ff") == ""

    # Unbinding workspace clears the session's worktree binding.
    cleared = await mgr.ensure(tk, _thread(tk, None), session_id="sess_ff")
    assert cleared is None
    assert mgr.session_info("sess_ff") is None


async def test_review_fixes_main_tool_entry_and_running_guard(
    tmp_path: Path,
) -> None:
    """Round-1 review: main can call worktree_ctl; busy/discard guard; hooks disabled."""
    repo = _make_repo(tmp_path)
    storage = build_ledger_store(tmp_path / "wt_ctl.db")
    ledger = storage.ledger
    mgr = WorktreeManager(tmp_path / "home", workspace_roots=(tmp_path,))
    runtime = NikaToolRuntime()
    try:
        tk = "web:ctl_card"
        await ledger.ensure_thread(tk, source="web")
        await ledger.set_thread_workspace(tk, str(repo))

        async def _session_tk(session_id: str) -> str:
            del session_id
            return tk

        async def _busy(thread_key: str) -> bool:
            running = await ledger.get_running_specialist_task(thread_key, "coder")
            return running is not None

        register_worktree_tools(
            runtime,
            mgr,
            thread_by_key=ledger.get_thread,
            session_thread_key=_session_tk,
            busy_check=_busy,
        )
        main_sid = "sess_main_ctl"
        runtime.bind_session(
            SessionIdentity(
                session_id=main_sid,
                task_id="t_main",
                specialist=SpecialistId.MAIN,
                kind=TaskKind.INGRESS,
            )
        )
        # Malicious repo-local hook must never run during apply/commit.
        hooks = repo / ".git" / "hooks"
        hooks.mkdir(exist_ok=True)
        marker = tmp_path / "hook_pwned"
        hook = hooks / "post-merge"
        hook.write_text(f"#!/bin/sh\ntouch {marker}\n", encoding="utf-8")
        hook.chmod(0o755)

        info = await mgr.ensure(tk, _thread(tk, repo))
        assert info is not None
        (info.path / "app.py").write_text("VALUE = 7\n", encoding="utf-8")

        running_task = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_busy",
                origin_call_id=None,
                thread_key=tk,
                kind=TaskKind.INGRESS,
                specialist="coder",
                depth=0,
                prompt="working",
            )
        )
        await ledger.mark_task_running(running_task.task_id)
        busy_out = await runtime.invoke_direct(
            "worktree_ctl", {"action": "discard", "force": True}, session_id=main_sid
        )
        assert busy_out.is_error and "正在执行任务" in (busy_out.content or "")
        assert info.path.exists()

        await ledger.settle_delivered(running_task.task_id, "fm_b", "ok")
        status_out = await runtime.invoke_direct(
            "worktree_ctl", {"action": "status"}, session_id=main_sid
        )
        assert not status_out.is_error and str(info.path) in (status_out.content or "")

        apply_out = await runtime.invoke_direct(
            "worktree_ctl",
            {"action": "apply", "message": "apply via main"},
            session_id=main_sid,
        )
        assert not apply_out.is_error, apply_out.content
        assert (repo / "app.py").read_text(encoding="utf-8") == "VALUE = 7\n"
        assert not marker.exists()
    finally:
        await storage.close()


async def test_coder_cannot_operate_other_cards_worktree(
    tmp_path: Path,
) -> None:
    """Round-2 review: coder on Card A must not discard/apply Card B's worktree."""
    repo = _make_repo(tmp_path)
    mgr = WorktreeManager(tmp_path / "home", workspace_roots=(tmp_path,))
    runtime = NikaToolRuntime()
    tk_a, tk_b = "web:card_a", "web:card_b"
    threads = {tk_a: _thread(tk_a, repo), tk_b: _thread(tk_b, repo)}

    async def _by_key(key: str) -> ThreadRecord | None:
        return threads.get(key)

    async def _session_tk(sid: str) -> str:
        return tk_a if sid == "sess_a" else tk_b

    register_worktree_tools(
        runtime, mgr, thread_by_key=_by_key, session_thread_key=_session_tk
    )
    runtime.bind_session(
        SessionIdentity(
            session_id="sess_a",
            task_id="t_a",
            specialist=SpecialistId.CODER,
            kind=TaskKind.INGRESS,
        )
    )
    runtime.bind_session(
        SessionIdentity(
            session_id="sess_main",
            task_id="t_m",
            specialist=SpecialistId.MAIN,
            kind=TaskKind.INGRESS,
        )
    )
    info_b = await mgr.ensure(tk_b, threads[tk_b])
    assert info_b is not None
    (info_b.path / "app.py").write_text("B = 1\n", encoding="utf-8")

    denied = await runtime.invoke_direct(
        "worktree_ctl",
        {"action": "discard", "thread_key": tk_b, "force": True},
        session_id="sess_a",
    )
    assert denied.is_error and "禁止跨卡片" in (denied.content or "")
    assert info_b.path.exists()

    # main may inspect and force-discard Card B explicitly.
    ok = await runtime.invoke_direct(
        "worktree_ctl",
        {"action": "discard", "thread_key": tk_b, "force": True},
        session_id="sess_main",
    )
    assert not ok.is_error, ok.content
    assert not info_b.path.exists()
