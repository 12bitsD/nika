"""Invariants for PR-T2: unified read scope, readonly bash, plan mode, orphans."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import Completed, ToolCall, ToolEffect, ToolExecutionMode

from nika.config import (
    NikaConfig,
    SpecialistRouteConfig,
    WikiRepoConfig,
    WorkspaceConfig,
    load_nika_config,
)
from nika.contracts import (
    IngressEnvelope,
    IngressSource,
    ReplyKind,
    ReplyTarget,
    SessionIdentity,
    SpecialistId,
    TaskKind,
)
from nika.core.tools import NikaToolRuntime
from nika.daemon.assembly import (
    ALL_DECLARED_TOOLS,
    _assemble_serve_tool_runtime,
)
from nika.eval.fixtures import InMemoryFeishuDocStore
from nika.memory.wiki import (
    WikiMount,
    register_read_tool,
    register_wiki_tool,
)
from nika.runtime.team_ops import register_team_ops
from nika.skills.packs import load_specialist_packs
from nika.tool_compact import compact_parameters
from nika.workspace.extensions import FilesystemExtensionEngine
from nika.workspace.plan_mode import record_task_plan_taint
from nika.workspace.workspace import (
    WorkspaceMount,
    register_workspace_tools,
)
from tests.support import build_ledger_store

REPO_ROOT = Path(__file__).resolve().parents[1]


def _serve_cfg(tmp_path: Path, **overrides: Any) -> NikaConfig:
    tmp_path.mkdir(parents=True, exist_ok=True)
    base = load_nika_config(tmp_path / "missing.toml")
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    work = tmp_path / "wiki_work"
    personal = tmp_path / "wiki_personal"
    work.mkdir(exist_ok=True)
    personal.mkdir(exist_ok=True)
    return replace(
        base,
        runtime=replace(
            base.runtime,
            home_dir=tmp_path / "home",
            db_path=tmp_path / "serve.db",
            memory_dir=tmp_path / "memory",
            extensions_dir=tmp_path / "ext",
        ),
        workspace=WorkspaceConfig(
            roots=(ws,), scratch_root=tmp_path / "scratch"
        ),
        wikis={
            "work": WikiRepoConfig(name="work", root_path=work),
            "personal": WikiRepoConfig(
                name="personal", root_path=personal
            ),
        },
        specialists=overrides.get("specialists", {}),
    )


async def _serve_runtime(
    tmp_path: Path,
    *,
    lark_cli_available: bool = False,
    specialists: dict[str, SpecialistRouteConfig] | None = None,
):
    cfg = _serve_cfg(tmp_path, specialists=specialists or {})
    ledger = build_ledger_store(tmp_path / "serve.db")
    client = httpx.AsyncClient()
    runtime = _assemble_serve_tool_runtime(
        cfg=cfg,
        store=ledger.store,
        ledger=ledger.ledger,
        wiki_registry=None,
        extension_engine=FilesystemExtensionEngine(
            cfg.runtime.extensions_dir
        ),
        env={
            "NIKA_POCKET_BASE_URL": "http://pocket.local",
            "NIKA_POCKET_TOKEN": "tok",
        },
        callback_http=client,
        lark_cli_available=lark_cli_available,
        feishu_doc_transport=InMemoryFeishuDocStore(),
    )
    register_team_ops(
        runtime, ledger.ledger, ledger.store, specialists=("coder", "eval")
    )
    return runtime, ledger, client


@pytest.mark.asyncio
async def test_read_grep_wiki_share_unified_read_scope(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    scratch = tmp_path / "scratch"
    work = tmp_path / "work"
    personal = tmp_path / "personal"
    for path in (ws, scratch, work, personal):
        path.mkdir()
    (ws / "a.txt").write_text("ws_unique_token\n", encoding="utf-8")
    (scratch / "s.txt").write_text("scratch_unique_token\n", encoding="utf-8")
    (work / "notes.md").write_text("wiki_unique_token\n", encoding="utf-8")
    (personal / "p.md").write_text("personal_token\n", encoding="utf-8")
    wiki_repos = {"work": work, "personal": personal}
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(
            roots=(ws,),
            scratch_roots=(scratch,),
            wiki_repos=wiki_repos,
        ),
    )
    register_read_tool(
        runtime,
        read_roots=(ws, scratch),
        scratch_roots=(scratch,),
        wiki_repos=wiki_repos,
    )
    register_wiki_tool(
        runtime,
        WikiMount(repos=wiki_repos, cache_dir=tmp_path / "cache"),
    )
    allowed_roles = (
        SpecialistId.MAIN,
        SpecialistId.CODER,
        SpecialistId.DOC_RESEARCH,
        SpecialistId.EVAL,
    )
    allowed_paths = (
        (str(ws / "a.txt"), "ws_unique_token"),
        (str(scratch / "s.txt"), "scratch_unique_token"),
        (str(work / "notes.md"), "wiki_unique_token"),
        ("work:notes.md", "wiki_unique_token"),
    )
    for role in allowed_roles:
        ident = SessionIdentity(
            session_id=f"s_{role}",
            task_id=f"t_{role}",
            specialist=role,
            kind=TaskKind.INGRESS,
            depth=0,
        )
        runtime.bind_session(ident)
        for raw_path, token in allowed_paths:
            read_res = await runtime.invoke_direct(
                "read", {"path": raw_path}, session_id=ident.session_id
            )
            assert read_res.is_error is False, (role, raw_path, read_res)
            assert token in read_res.content
            grep_res = await runtime.invoke_direct(
                "grep",
                {"pattern": token, "path": raw_path},
                session_id=ident.session_id,
            )
            assert grep_res.is_error is False, (role, raw_path, grep_res)
            assert token in grep_res.content
        for denied in ("/etc/passwd", str(tmp_path / "outside.txt")):
            read_res = await runtime.invoke_direct(
                "read", {"path": denied}, session_id=ident.session_id
            )
            grep_res = await runtime.invoke_direct(
                "grep",
                {"pattern": "x", "path": denied},
                session_id=ident.session_id,
            )
            assert read_res.is_error is True
            assert grep_res.is_error is True
            assert "[TOOL_ERROR code=PATH_OUTSIDE_ROOTS]" in read_res.content
            assert "[TOOL_ERROR code=PATH_OUTSIDE_ROOTS]" in grep_res.content
            assert "allowed_roots=" in grep_res.content
            assert str(work.resolve()) in grep_res.content

    top_ident = SessionIdentity(
        session_id="s_top",
        task_id="t_top",
        specialist=SpecialistId.TOP_TALENT,
        kind=TaskKind.INGRESS,
        depth=0,
    )
    runtime.bind_session(top_ident)
    top_read = await runtime.invoke_direct(
        "read",
        {"path": str(scratch / "s.txt")},
        session_id=top_ident.session_id,
    )
    top_grep = await runtime.invoke_direct(
        "grep",
        {"pattern": "scratch_unique_token", "path": str(scratch / "s.txt")},
        session_id=top_ident.session_id,
    )
    assert top_read.is_error is False and top_grep.is_error is False
    for denied in (str(ws / "a.txt"), str(work / "notes.md"), "work:notes.md"):
        read_res = await runtime.invoke_direct(
            "read", {"path": denied}, session_id=top_ident.session_id
        )
        grep_res = await runtime.invoke_direct(
            "grep",
            {"pattern": "x", "path": denied},
            session_id=top_ident.session_id,
        )
        assert read_res.is_error is True, denied
        assert grep_res.is_error is True, denied

    search = await runtime.invoke_direct(
        "wiki",
        {
            "action": "search",
            "query": "wiki_unique_token",
            "scope": "wiki",
            "mode": "literal",
        },
        session_id="s_coder",
    )
    assert search.is_error is False, search.content
    assert "wiki_unique_token" in search.content


def _bash_spec(runtime: NikaToolRuntime, command: str) -> Any:
    call = ToolCall(
        call_id="c_bash",
        name="bash",
        arguments=json.dumps({"command": command}),
    )
    validated, issues = runtime.validate([call])
    assert issues == (), (command, issues)
    return validated[0].spec


@pytest.mark.asyncio
async def test_pure_readonly_bash_refiner_is_fail_closed(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("needle\n", encoding="utf-8")
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime, WorkspaceMount(roots=(ws,), scratch_roots=(ws,))
    )
    readonly_cmds = (
        "rg needle",
        "grep -n needle a.txt",
        "cat a.txt",
        "head -n 5 a.txt",
        "tail -n 5 a.txt",
        "ls -la",
        "tree .",
        "pwd",
        "wc -l a.txt",
        "git status --short",
        "git log --oneline -5",
        "git diff",
        "git show HEAD",
        "git branch -a",
        "cat a.txt && ls -la",
        "rg needle | head -n 5",
    )
    for cmd in readonly_cmds:
        spec = _bash_spec(runtime, cmd)
        assert spec.mode == ToolExecutionMode.PARALLEL, cmd
        assert spec.effect == ToolEffect.READ_ONLY, cmd
    write_cmds = (
        "rg x > out.txt",
        "uniq a.txt out.txt",
        "uniq a b",
        "pytest --collect-only",
        "pytest --collect-only -q",
        "rg x >> out.txt",
        "cat a.txt | tee out.txt",
        "echo hi > out",
        "ls; touch pwn",
        "cat a.txt && rm b",
        "sed -i s/a/b/ a.txt",
        "git commit -m x",
        "git add a.txt",
        "git push origin main",
        "git checkout main",
        "git reset --hard",
        "git branch -D old",
        "git -c alias.st=!touch\ pwn st",
        'python -c "open("f","w").write("x")"',
        "python3 -c 'print(1)'",
        "find . -delete",
        "find . -exec touch pwn +",
        "rg --pre 'touch pwn' x",
        "sort -o out.txt a.txt",
        "bash -c 'ls'",
        "FOO=bar ls",
        "echo $(touch pwn)",
    )
    for cmd in write_cmds:
        spec = _bash_spec(runtime, cmd)
        assert spec.mode == ToolExecutionMode.EXCLUSIVE, cmd
        assert spec.effect == ToolEffect.NON_IDEMPOTENT, cmd
    for extra_args in ({"device": "n1"}, {"detach": True}):
        call = ToolCall(
            call_id="c_remote",
            name="bash",
            arguments=json.dumps({"command": "ls", **extra_args}),
        )
        validated, issues = runtime.validate([call])
        assert issues == ()
        assert validated[0].spec.mode == ToolExecutionMode.EXCLUSIVE
        assert validated[0].spec.effect == ToolEffect.NON_IDEMPOTENT


@pytest.mark.asyncio
async def test_plan_mode_keeps_readonly_actions_and_blocks_writes(
    tmp_path: Path,
) -> None:
    runtime, ledger, client = await _serve_runtime(tmp_path)
    try:
        work = tmp_path / "wiki_work"
        (work / "notes.md").write_text(
            "plan_wiki_needle\n", encoding="utf-8"
        )
        ws = tmp_path / "ws"
        (ws / "README.md").write_text("hello plan\n", encoding="utf-8")
        tk = "web:plan_t2"
        await ledger.ledger.set_thread_execution_mode(tk, "plan")
        await ledger.ledger.accept_ingress(
            IngressEnvelope(
                "ev_plan",
                IngressSource.WEB,
                tk,
                "plan work",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        task = await ledger.ledger.get_active_task(tk)
        assert task is not None and task.plan_taint is True
        record_task_plan_taint(task.task_id, True)
        ident = SessionIdentity(
            task.session_id, task.task_id, "main", TaskKind.INGRESS, 0
        )
        allowed = frozenset(spec.name for spec in runtime.catalog())
        scoped = runtime.scope(ident, allowed)
        outer = runtime.wrap_outermost(scoped, ident)
        catalog_names = {spec.name for spec in outer.catalog()}
        assert {
            "wiki",
            "job_ctl",
            "team_ctl",
            "session_ctl",
            "bash",
            "read",
            "grep",
            "submit_plan",
        } <= catalog_names
        assert "write" not in catalog_names and "edit" not in catalog_names

        async def _exec(name: str, args: dict[str, Any]) -> Any:
            call = ToolCall(
                call_id=f"c_{name}",
                name=name,
                arguments=json.dumps(args, ensure_ascii=False),
            )
            return await outer.execute(
                call,
                args,
                session_id=task.session_id,
                turn=1,
                step=1,
                cancel=asyncio.Event(),
            )

        search = await _exec(
            "wiki",
            {
                "action": "search",
                "query": "plan_wiki_needle",
                "scope": "wiki",
                "mode": "literal",
            },
        )
        assert isinstance(search, Completed) and search.is_error is False, (
            search
        )
        assert "plan_wiki_needle" in search.content
        roster = await _exec("team_ctl", {"action": "roster"})
        assert isinstance(roster, Completed) and roster.is_error is False
        cat = await _exec("bash", {"command": "cat README.md", "cwd": str(ws)})
        assert isinstance(cat, Completed) and cat.is_error is False
        assert "hello plan" in cat.content

        denied_calls = (
            (
                "wiki",
                {
                    "action": "upsert",
                    "repo": "work",
                    "path": "pwn.md",
                    "content": "x",
                },
            ),
            ("team_ctl", {"action": "clear", "specialist": "coder"}),
            ("session_ctl", {"action": "rename", "title": "pwn"}),
            ("bash", {"command": "touch pwn", "cwd": str(ws)}),
            ("bash", {"command": "echo x > pwn", "cwd": str(ws)}),
            ("write", {"path": str(ws / "pwn"), "content": "x"}),
        )
        for name, args in denied_calls:
            out = await _exec(name, args)
            assert isinstance(out, (Completed,)) or not out.is_error
            assert getattr(out, "is_error", True) is True, (name, args, out)
            assert not (ws / "pwn").exists()
            assert not (work / "pwn.md").exists()
    finally:
        await client.aclose()
        await ledger.close()


@pytest.mark.asyncio
async def test_orphan_tools_cleaned_and_pack_declarations_consistent(
    tmp_path: Path,
) -> None:
    runtime, ledger, client = await _serve_runtime(
        tmp_path / "no_lark", lark_cli_available=False
    )
    try:
        names = {spec.name for spec in runtime.catalog()}
        assert {
            "watch_ctl",
            "schedule_ctl",
            "search_trace",
            "git_host_push",
        } <= names
        assert "lark_read" not in names and "lark_full" not in names
        assert not (
            {"wiki_locate", "wiki_read", "wiki_propose_or_write"} & names
        )
        packs = load_specialist_packs(
            REPO_ROOT / "specialists",
            available_tools=ALL_DECLARED_TOOLS,
        )
        pack_union = {
            tool for pack in packs.values() for tool in pack.tools
        }
        roles = runtime.roles_map()
        for name in names:
            assert (
                name in pack_union
                or bool(roles.get(name))
                or name == "submit_plan"
            ), f"orphan registered tool: {name}"
    finally:
        await client.aclose()
        await ledger.close()

    runtime2, ledger2, client2 = await _serve_runtime(
        tmp_path / "with_lark", lark_cli_available=True
    )
    try:
        names2 = {spec.name for spec in runtime2.catalog()}
        assert {"lark_read", "lark_full"} <= names2
        packs2 = load_specialist_packs(
            REPO_ROOT / "specialists",
            available_tools=ALL_DECLARED_TOOLS,
        )
        doc_tools = set(packs2[SpecialistId.DOC_RESEARCH].tools)
        assert {"lark_read", "lark_full"} <= doc_tools
    finally:
        await client2.aclose()
        await ledger2.close()


@pytest.mark.asyncio
async def test_pinned_disclosure_exposes_compact_composite_schemas_stably(
    tmp_path: Path,
) -> None:
    runtime, ledger, client = await _serve_runtime(tmp_path)
    try:
        ident = SessionIdentity(
            session_id="s_disc",
            task_id="t_disc",
            specialist=SpecialistId.CODER,
            kind=TaskKind.INGRESS,
            depth=0,
        )
        runtime.bind_session(ident)
        scoped = runtime.scope(
            ident, frozenset(spec.name for spec in runtime.catalog())
        )
        presented = runtime.present_for_session(scoped, ident, "on")
        full = {spec.name: spec for spec in runtime.catalog()}
        specs = {spec.name: spec for spec in presented.catalog()}
        for name in ("wiki", "pocket"):
            projected = specs[name]
            assert "oneOf" in projected.parameters, name
            assert "refer" not in projected.parameters.get("properties", {})
            assert projected.parameters == compact_parameters(
                full[name].parameters
            )
            assert len(projected.description) <= 60
        first_bytes = json.dumps(
            [
                {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": spec.parameters,
                }
                for spec in sorted(
                    presented.catalog(), key=lambda s: s.name
                )
            ],
            sort_keys=True,
            ensure_ascii=False,
        )
        probe_args: dict[str, Any] = {}
        probe = await presented.execute(
            ToolCall("c_probe", "wiki", "{}"),
            probe_args,
            session_id=ident.session_id,
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(probe, Completed)
        assert probe.is_error is False
        second_bytes = json.dumps(
            [
                {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": spec.parameters,
                }
                for spec in sorted(
                    presented.catalog(), key=lambda s: s.name
                )
            ],
            sort_keys=True,
            ensure_ascii=False,
        )
        assert first_bytes == second_bytes
    finally:
        await client.aclose()
        await ledger.close()
