"""User-defined specialist packs (~/.nika/specialists) regression tests."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest
from nextloop import CandidateRequest, FinishReason, ModelResponse, ToolContext

from nika.config import load_nika_config
from nika.contracts import (
    SessionIdentity,
    SpecialistId,
    TaskKind,
    parse_specialist,
)
from nika.core.tools import NikaToolRuntime
from nika.daemon.assembly import ALL_DECLARED_TOOLS, _load_serve_packs
from nika.runtime.scheduler import NikaScheduler
from nika.skills.packs import SpecialistPack, load_specialist_packs
from nika.workspace.workspace import WorkspaceMount, register_workspace_tools
from tests.support import REPO_ROOT, build_ledger_store, make_scheduler_deps

_FRONTEND_TOML = """schema = "nika.specialist/v1"
name = "frontend"
min_nextloop = "1.3.3"
event_schema = "1.1"
tools = ["read", "grep", "write", "edit", "report_task"]
skills = []
"""


def _make_user_pack(
    home_dir: Path, name: str, toml_text: str = _FRONTEND_TOML
) -> Path:
    pack_dir = home_dir / "specialists" / name
    pack_dir.mkdir(parents=True, exist_ok=True)
    (pack_dir / "pack.toml").write_text(toml_text, encoding="utf-8")
    (pack_dir / "AGENTS.md").write_text(
        f"You are {name}, a custom UI specialist.", encoding="utf-8"
    )
    return pack_dir


class _RecordingProvider:
    def __init__(self) -> None:
        self.system_prompts: list[str] = []

    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: Any,
    ) -> ModelResponse:
        del attempt, cancel
        sys_txt = "\n".join(
            m.content for m in request.messages if m.role == "system"
        )
        self.system_prompts.append(sys_txt)
        if "custom UI specialist" in sys_txt:
            return ModelResponse(
                content='{"status":"done","summary":"ui ok"}',
                finish_reason=FinishReason.STOP,
            )
        return ModelResponse(content="main ok", finish_reason=FinishReason.STOP)


def _packs_with_frontend(home_dir: Path) -> dict[Any, SpecialistPack]:
    return load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=ALL_DECLARED_TOOLS,
        shared_skills_dir=REPO_ROOT / "skills",
        home_dir=home_dir,
    )


def test_user_specialist_loads_and_skips_broken_or_main_override(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    _make_user_pack(home, "frontend")
    _make_user_pack(home, "broken", toml_text="not = [valid")
    _make_user_pack(
        home,
        "main",
        toml_text=_FRONTEND_TOML.replace('name = "frontend"', 'name = "main"'),
    )
    packs = _packs_with_frontend(home)
    names = {str(p.specialist) for p in packs.values()}
    assert "frontend" in names
    assert "broken" not in names
    fe = next(p for p in packs.values() if str(p.specialist) == "frontend")
    assert "custom UI specialist" in fe.loop_config.system_prompt
    main_pack = next(p for p in packs.values() if str(p.specialist) == "main")
    assert "custom UI specialist" not in main_pack.loop_config.system_prompt
    _make_user_pack(
        home,
        "coder",
        toml_text=_FRONTEND_TOML.replace('name = "frontend"', 'name = "coder"'),
    )
    packs2 = _packs_with_frontend(home)
    coder_pack = next(
        p for p in packs2.values() if str(p.specialist) == "coder"
    )
    assert "custom UI specialist" not in coder_pack.loop_config.system_prompt
    assert "skill_manage" not in fe.tools
    assert "tool_manage" not in fe.tools


def test_serve_packs_load_home_specialists(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _make_user_pack(home, "frontend")
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        f'[runtime]\nhome_dir = "{home}"\n', encoding="utf-8"
    )
    cfg = load_nika_config(cfg_file)
    runtime = NikaToolRuntime()
    from nika.workspace.workspace import register_workspace_tools as reg_ws

    reg_ws(runtime, WorkspaceMount(roots=(tmp_path,)))
    packs = _load_serve_packs(REPO_ROOT, runtime, cfg)
    assert any(str(p.specialist) == "frontend" for p in packs.values())


async def test_dynamic_peer_enums_and_custom_specialist_dispatch(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    _make_user_pack(home, "frontend")
    storage = build_ledger_store(tmp_path / "custom.db")
    runtime = NikaToolRuntime()
    provider = _RecordingProvider()
    sched = NikaScheduler(
        make_scheduler_deps(
            storage,
            provider,
            runtime,
            packs=_packs_with_frontend(home),
        )
    )
    runtime.bind_session(
        SessionIdentity(
            session_id="direct",
            task_id="t_main",
            specialist=SpecialistId.MAIN,
            kind=TaskKind.INGRESS,
        )
    )
    try:
        from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget

        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "ev_c1", "web", "web:custom", "hi",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        runtime.bind_session(
            SessionIdentity(
                session_id="direct",
                task_id=dec.task.task_id,
                specialist=SpecialistId.MAIN,
                kind=TaskKind.INGRESS,
            )
        )
        by_name = {s.name: s for s in runtime.catalog()}
        for tool_name in ("message_peer", "consult_peer"):
            props = by_name[tool_name].parameters["properties"]
            enum = props["specialist"]["enum"]
            assert "frontend" in enum, tool_name
        team_branches = {
            branch["properties"]["action"]["const"]: branch["properties"]
            for branch in by_name["team_ctl"].parameters["oneOf"]
        }
        assert "frontend" in team_branches["queue"]["specialist"]["enum"]
        assert "frontend" in team_branches["clear"]["specialist"]["enum"]

        bad = await runtime.invoke_direct(
            "message_peer", {"specialist": "nonexistent", "message": "hi"}
        )
        assert bad.is_error
        ok = await runtime.invoke_direct(
            "message_peer",
            {"specialist": "frontend", "message": "build a button"},
        )
        assert not ok.is_error, ok.content
        await asyncio.wait_for(sched.drain(), timeout=10)
        assert any(
            "custom UI specialist" in sp for sp in provider.system_prompts
        )
        payload = json.dumps(ok.content)
        assert "frontend" in payload or "ui ok" in payload
    finally:
        await sched.close()
        await storage.close()


async def test_write_guard_blocks_specialists_and_nika_dirs(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    runtime = NikaToolRuntime()
    runtime.bind_session(
        SessionIdentity(
            session_id="direct",
            task_id="t_guard",
            specialist=SpecialistId.CODER,
            kind=TaskKind.INGRESS,
        )
    )
    custom_home = root / "custom_home"
    register_workspace_tools(
        runtime,
        WorkspaceMount(
            roots=(root,),
            denied_write_roots=(custom_home / "specialists",),
        ),
        base_env={"PATH": os.defpath},
    )
    for rel in (
        ".nika/specialists/evil/pack.toml",
        "specialists/evil/pack.toml",
        "custom_home/specialists/evil/pack.toml",
    ):
        res = await runtime.invoke_direct(
            "write", {"path": str(root / rel), "content": "x"}
        )
        assert res.is_error, rel
    for rel in ("src/app.py", "src/specialists/foo.py"):
        good = await runtime.invoke_direct(
            "write", {"path": str(root / rel), "content": "x = 1\n"}
        )
        assert not good.is_error, f"{rel}: {good.content}"


async def test_reload_rebuilds_peer_schema_without_mutating_live_schema(
    tmp_path: Path,
) -> None:
    import httpx
    from nextloop import SQLiteEventStore

    from nika.daemon.assembly import build_configured_serve_runtime
    from nika.workspace.extensions import FilesystemExtensionEngine

    home = tmp_path / "home"
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        f'[runtime]\nhome_dir = "{home}"\n'
        f'[workspace]\nroots = ["{tmp_path}"]\n',
        encoding="utf-8",
    )
    cfg = load_nika_config(cfg_file)
    db_path = tmp_path / "reload.db"
    store = SQLiteEventStore(str(db_path))
    storage = build_ledger_store(db_path)
    store.close()
    ext = FilesystemExtensionEngine(home / "extensions")
    async with httpx.AsyncClient() as http_client:
        first = build_configured_serve_runtime(
            repo_root=REPO_ROOT,
            cfg=cfg,
            store=storage.store,
            ledger=storage.ledger,
            extension_engine=ext,
            env={"PATH": os.defpath},
            callback_http=http_client,
        )
        sched = NikaScheduler(
            make_scheduler_deps(
                storage,
                _RecordingProvider(),
                first.runtime,
                packs=first.packs,
            )
        )
        before_spec = next(
            s for s in first.runtime.catalog() if s.name == "message_peer"
        )
        before_bytes = json.dumps(before_spec.parameters, sort_keys=True)
        assert "frontend" not in before_bytes

        _make_user_pack(home, "frontend")
        second = build_configured_serve_runtime(
            repo_root=REPO_ROOT,
            cfg=cfg,
            store=storage.store,
            ledger=storage.ledger,
            extension_engine=ext,
            env={"PATH": os.defpath},
            callback_http=http_client,
        )
        second.runtime.handoff_sessions_from(sched._deps.runtime)
        sched._deps.runtime = second.runtime
        sched._deps.packs = second.packs
        sched._register_orchestration_tools()

        after_bytes = json.dumps(before_spec.parameters, sort_keys=True)
        assert after_bytes == before_bytes
        new_spec = next(
            s for s in second.runtime.catalog() if s.name == "message_peer"
        )
        enum = new_spec.parameters["properties"]["specialist"]["enum"]
        assert "frontend" in enum
        await sched.close()
    await storage.close()


async def test_bash_blocks_writes_to_home_and_repo_specialists_dirs(
    tmp_path: Path,
) -> None:
    from nika.workspace.bash_guard import register_bash_guard

    ws = tmp_path / "ws"
    home = tmp_path / "custom_home"
    ws.mkdir()
    home.mkdir()
    runtime = NikaToolRuntime()
    runtime.bind_session(
        SessionIdentity(
            session_id="direct",
            task_id="t_bash_guard",
            specialist=SpecialistId.CODER,
            kind=TaskKind.INGRESS,
        )
    )
    register_workspace_tools(
        runtime,
        WorkspaceMount(
            roots=(ws, home),
            denied_write_roots=(home / "specialists", ws / "specialists"),
        ),
        base_env={"PATH": os.defpath},
    )
    register_bash_guard(
        runtime, specialist_dirs=(home / "specialists", ws / "specialists")
    )
    bad_commands = [
        "cat > ~/.nika/specialists/eval/AGENTS.md",
        'echo x > "$HOME/.nika/specialists/eval/pack.toml"',
        f"mkdir -p {home}/specialists/evil",
        f"cat > {ws}/specialists/coder/AGENTS.md",
    ]
    for cmd in bad_commands:
        res = await runtime.invoke_direct(
            "bash", {"command": cmd, "cwd": str(ws)}
        )
        assert res.is_error, cmd
    ok = await runtime.invoke_direct(
        "bash",
        {"command": "ls src/specialists 2>/dev/null || true", "cwd": str(ws)},
    )
    assert not ok.is_error, ok.content


def test_custom_specialist_admin_and_orchestration_tools_are_stripped(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    toml_with_admin = _FRONTEND_TOML.replace(
        'tools = ["read", "grep", "write", "edit", "report_task"]',
        "tools = [\n"
        '  "read", "write", "report_task",\n'
        '  "tool_manage", "skill_manage", "session_ctl",\n'
        '  "message_peer", "consult_peer", "team_ctl",\n'
        "]",
    )
    _make_user_pack(home, "frontend", toml_text=toml_with_admin)
    packs = _packs_with_frontend(home)
    fe = next(p for p in packs.values() if str(p.specialist) == "frontend")
    assert fe.tools == frozenset({"read", "write", "report_task"})


async def test_custom_specialist_cannot_invoke_tool_manage_end_to_end(
    tmp_path: Path,
) -> None:
    import httpx

    from nika.daemon.assembly import build_configured_serve_runtime
    from nika.workspace.extensions import FilesystemExtensionEngine

    home = tmp_path / "home"
    _make_user_pack(
        home,
        "frontend",
        toml_text=_FRONTEND_TOML.replace(
            'tools = ["read", "grep", "write", "edit", "report_task"]',
            'tools = ["read", "report_task", "tool_manage", "skill_manage"]',
        ),
    )
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        f'[runtime]\nhome_dir = "{home}"\n'
        f'[workspace]\nroots = ["{tmp_path}"]\n',
        encoding="utf-8",
    )
    cfg = load_nika_config(cfg_file)
    storage = build_ledger_store(tmp_path / "e2e.db")
    ext = FilesystemExtensionEngine(home / "extensions")
    async with httpx.AsyncClient() as client:
        built = build_configured_serve_runtime(
            repo_root=REPO_ROOT,
            cfg=cfg,
            store=storage.store,
            ledger=storage.ledger,
            extension_engine=ext,
            env={"PATH": os.defpath},
            callback_http=client,
        )
        fe_pack = next(
            p for p in built.packs.values() if str(p.specialist) == "frontend"
        )
        ident = SessionIdentity(
            session_id="s_fe",
            task_id="t_fe",
            specialist=parse_specialist("frontend"),
            kind=TaskKind.INGRESS,
        )
        built.runtime.bind_session(ident)
        visible = built.runtime.effective_tools(ident, fe_pack.tools)
        assert "read" in visible
        assert "report_task" in fe_pack.tools
        assert "tool_manage" not in visible
        assert "skill_manage" not in visible
        denied = await built.runtime.invoke_direct(
            "tool_manage",
            {"action": "grant", "tool": "bash", "role": "frontend"},
            session_id="s_fe",
        )
        assert denied.is_error
    await storage.close()


async def test_message_peer_rejects_hidden_specialist_pack(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    hidden_toml = _FRONTEND_TOML.replace(
        'name = "frontend"', 'name = "ghost"\nhidden = true'
    )
    _make_user_pack(home, "ghost", toml_text=hidden_toml)
    storage = build_ledger_store(tmp_path / "hidden.db")
    runtime = NikaToolRuntime()
    sched = NikaScheduler(
        make_scheduler_deps(
            storage,
            _RecordingProvider(),
            runtime,
            packs=_packs_with_frontend(home),
        )
    )
    try:
        from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget

        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "ev_h1", "web", "web:hidden", "hi",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        runtime.bind_session(
            SessionIdentity(
                session_id="direct",
                task_id=dec.task.task_id,
                specialist=SpecialistId.MAIN,
                kind=TaskKind.INGRESS,
            )
        )
        res = await runtime.invoke_direct(
            "message_peer", {"specialist": "ghost", "message": "hi"}
        )
        assert res.is_error
        with pytest.raises(ValueError, match="hidden"):
            await sched._handle_message_peer_tool(
                {"specialist": "ghost", "message": "hi"},
                ToolContext(
                    session_id="direct", turn=1, step=1, cancel=asyncio.Event()
                ),
            )
    finally:
        await sched.close()
        await storage.close()


async def test_route_tools_override_cannot_restore_custom_admin_tools(
    tmp_path: Path,
) -> None:
    import httpx
    from nextloop import SQLiteEventStore

    from nika.daemon.assembly import build_configured_serve_runtime
    from nika.workspace.extensions import FilesystemExtensionEngine

    home = tmp_path / ".nika"
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_user_pack(home, "reviewer", _FRONTEND_TOML.replace('"frontend"', '"reviewer"'))
    cfg_path = home / "config.toml"
    cfg_path.write_text(
        f'[runtime]\nhome_dir = "{home}"\n'
        f'[workspace]\nroots = ["{ws}"]\n'
        '[specialists.reviewer]\n'
        'tools = ["read", "tool_manage", "message_peer", "team_ctl"]\n',
        encoding="utf-8",
    )
    cfg = load_nika_config(cfg_path)
    db_path = tmp_path / "route_override.db"
    store = SQLiteEventStore(str(db_path))
    storage = build_ledger_store(db_path)
    store.close()
    try:
        async with httpx.AsyncClient() as http_client:
            configured = build_configured_serve_runtime(
                repo_root=REPO_ROOT,
                cfg=cfg,
                store=storage.store,
                ledger=storage.ledger,
                extension_engine=FilesystemExtensionEngine(
                    home / "extensions"
                ),
                env={"PATH": os.defpath},
                callback_http=http_client,
            )
            tools = configured.packs["reviewer"].tools
            assert "read" in tools
            assert {"tool_manage", "message_peer", "team_ctl"}.isdisjoint(tools)
    finally:
        await storage.close()
