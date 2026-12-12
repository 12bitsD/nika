"""User-defined specialist packs (~/.nika/specialists) regression tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from nextloop import CandidateRequest, FinishReason, ModelResponse
from support import REPO_ROOT, build_ledger_store, make_scheduler_deps

from nika.config import load_nika_config
from nika.contracts import SessionIdentity, SpecialistId, TaskKind
from nika.daemon.assembly import ALL_DECLARED_TOOLS, _load_serve_packs
from nika.packs import SpecialistPack, load_specialist_packs
from nika.scheduler import NikaScheduler
from nika.tools import NikaToolRuntime
from nika.workspace import WorkspaceMount, register_workspace_tools

_FRONTEND_TOML = """schema = "nika.specialist/v1"
name = "frontend"
min_nextloop = "1.3.1"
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
    from nika.workspace import register_workspace_tools as reg_ws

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
        for tool_name in ("message_peer", "consult_peer", "team_ctl"):
            props = by_name[tool_name].parameters["properties"]
            enum = props["specialist"]["enum"]
            assert "frontend" in enum, tool_name

        bad = await runtime.invoke_direct(
            "message_peer", {"specialist": "nonexistent", "message": "hi"}
        )
        assert bad.is_error
        ok = await runtime.invoke_direct(
            "message_peer",
            {"specialist": "frontend", "message": "build a button"},
        )
        assert not ok.is_error, ok.content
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
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(root,)),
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
    good = await runtime.invoke_direct(
        "write", {"path": str(root / "src" / "app.py"), "content": "x = 1\n"}
    )
    assert not good.is_error


async def test_reload_rebuilds_peer_schema_without_mutating_live_schema(
    tmp_path: Path,
) -> None:
    import httpx
    from nextloop import SQLiteEventStore

    from nika.daemon.assembly import build_configured_serve_runtime
    from nika.extensions import FilesystemExtensionEngine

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
