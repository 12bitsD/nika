"""User specialist packs validate against the live tool catalog safely."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from nextloop import HarnessError, SQLiteEventStore, ToolCall

from nika.config import NikaConfig, _parse_runtime
from nika.contracts import SessionIdentity, SpecialistId, TaskKind, TaskStatus
from nika.core.tools import NikaToolRuntime
from nika.daemon.assembly import (
    ALL_DECLARED_TOOLS,
    ConfiguredServeRuntime,
    build_configured_serve_runtime,
)
from nika.runtime.scheduler import NikaScheduler, SchedulerDeps
from nika.skills.packs import SpecialistPack, load_specialist_packs
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import TaskRecord
from nika.workspace.extensions import FilesystemExtensionEngine

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_extension(ext_dir: Path, name: str) -> None:
    tool_dir = ext_dir / "tools" / name
    tool_dir.mkdir(parents=True)
    (tool_dir / "tool.json").write_text(
        '{"name":"' + name + '","description":"ext tool",'
        '"parameters":{"type":"object","properties":{}}}',
        encoding="utf-8",
    )
    runner = tool_dir / "run"
    runner.write_text('#!/bin/sh\necho "ext-ok"\n', encoding="utf-8")
    runner.chmod(0o755)


def _make_user_pack(home: Path, name: str, tools: list[str]) -> None:
    pack_dir = home / "specialists" / name
    pack_dir.mkdir(parents=True)
    (pack_dir / "AGENTS.md").write_text("You are reviewer.", encoding="utf-8")
    tool_lines = ",\n".join(f'  "{t}"' for t in tools)
    (pack_dir / "pack.toml").write_text(
        'schema = "nika.specialist/v1"\n'
        f'name = "{name}"\n'
        'min_nextloop = "1.3.2"\n'
        'event_schema = "1.1"\n'
        f"tools = [\n{tool_lines},\n]\n",
        encoding="utf-8",
    )


def _task(
    task_id: str, role: str, kind: TaskKind, *, plan_taint: bool
) -> TaskRecord:
    return TaskRecord(
        task_id=task_id,
        session_id=f"sess_{task_id}",
        parent_task_id=None,
        origin_event_id="ev_1",
        origin_call_id=None,
        thread_key="web:pack_cat",
        kind=kind,
        specialist=role,
        depth=0 if kind != TaskKind.CONSULT else 1,
        status=TaskStatus.QUEUED,
        report_status=None,
        prompt="review",
        reply_target=None,
        summary="",
        final_message_id=None,
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
        plan_taint=plan_taint,
    )


def _make_sched(
    ledger: NikaLedger, store: SQLiteEventStore, rt: ConfiguredServeRuntime
) -> NikaScheduler:
    from nika.im.feishu import RecordedFeishuTransport

    return NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=cast(Any, object()),
            runtime=rt.runtime,
            packs=rt.packs,
            specialist_tools=rt.specialist_tools,
            feishu_transport=RecordedFeishuTransport(),
        )
    )


def _assert_pack_grants(pack: SpecialistPack) -> None:
    assert {"read", "hello_ext", "bash", "write"} <= set(pack.tools)
    forbidden = {
        "message_peer",
        "consult_peer",
        "team_ctl",
        "tool_manage",
        "skill_manage",
        "session_ctl",
    }
    assert pack.tools.isdisjoint(forbidden)


async def _assert_mode_scopes(
    sched: NikaScheduler, runtime: NikaToolRuntime, pack: SpecialistPack
) -> None:
    normal, _ = await sched._runtime_for_task(
        _task("t_norm", "reviewer", TaskKind.DISPATCH, plan_taint=False),
        pack,
    )
    normal_names = {s.name for s in normal.catalog()}
    assert "hello_ext" in normal_names
    assert {"write", "bash"} <= normal_names

    planned, _ = await sched._runtime_for_task(
        _task("t_plan", "reviewer", TaskKind.DISPATCH, plan_taint=True),
        pack,
    )
    plan_names = {s.name for s in planned.catalog()}
    assert "submit_plan" in plan_names
    assert {"write", "bash", "hello_ext"}.isdisjoint(plan_names)

    ident = SessionIdentity(
        session_id="sess_t_consult",
        task_id="t_consult",
        specialist="reviewer",
        kind=TaskKind.CONSULT,
        depth=1,
    )
    outer = runtime.wrap_outermost(runtime.scope(ident, pack.tools), ident)
    vetoed = await outer.execute(
        ToolCall("c1", "hello_ext", "{}"),
        {},
        session_id="sess_t_consult",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert getattr(vetoed, "is_error", False) is True


async def test_user_pack_extension_tools_and_guards(tmp_path: Path) -> None:
    home = tmp_path / "home"
    ext_dir = home / "extensions"
    _make_extension(ext_dir, "hello_ext")
    _make_user_pack(
        home,
        "reviewer",
        [
            "read",
            "hello_ext",
            "submit_plan",
            "bash",
            "write",
            "message_peer",
            "consult_peer",
            "team_ctl",
            "tool_manage",
            "skill_manage",
            "session_ctl",
        ],
    )
    cfg = NikaConfig(runtime=_parse_runtime({"home_dir": str(home)}))
    store = SQLiteEventStore(str(tmp_path / "t.db"))
    ledger = NikaLedger(tmp_path / "t.db")
    async with httpx.AsyncClient() as http:
        rt = build_configured_serve_runtime(
            repo_root=REPO_ROOT,
            cfg=cfg,
            store=store,
            ledger=ledger,
            extension_engine=FilesystemExtensionEngine(ext_dir),
            env={},
            callback_http=http,
        )
    try:
        assert "reviewer" in rt.packs, "user pack with extension tool skipped"
        pack = rt.packs["reviewer"]
        _assert_pack_grants(pack)
        sched = _make_sched(ledger, store, rt)
        try:
            await _assert_mode_scopes(sched, rt.runtime, pack)
        finally:
            await sched.close()
    finally:
        await ledger.close()


def test_builtin_pack_unknown_tool_still_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "specialists"
    (root / "_shared").mkdir(parents=True)
    (root / "SYSTEM.md").write_text("sys", encoding="utf-8")
    bad = root / SpecialistId.CODER.value
    bad.mkdir()
    (bad / "AGENTS.md").write_text("coder", encoding="utf-8")
    (bad / "pack.toml").write_text(
        'schema = "nika.specialist/v1"\nname = "coder"\n'
        'min_nextloop = "1.3.2"\nevent_schema = "1.1"\n'
        'tools = ["read", "not_a_real_tool"]\n',
        encoding="utf-8",
    )
    with pytest.raises(HarnessError, match="unknown tools"):
        load_specialist_packs(root, available_tools=ALL_DECLARED_TOOLS)
