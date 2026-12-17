"""Tool role ownership, on-demand schema disclosure, and self-service grants."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import (
    Completed,
    FinishReason,
    ModelResponse,
    SQLiteEventStore,
    ToolCall,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from nika.config import WikiRepoConfig, WorkspaceConfig, load_nika_config
from nika.contracts import (
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    SessionIdentity,
    SpecialistId,
    TaskKind,
)
from nika.core.tool_actions import ActionSchema, ActionSpec
from nika.core.tool_disclosure import DisclosureToolRuntime
from nika.core.tools import NikaToolRuntime
from nika.daemon.assembly import (
    ALL_DECLARED_TOOLS,
    _apply_boot_grants,
    _assemble_serve_tool_runtime,
)
from nika.eval.fixtures import InMemoryFeishuDocStore, LocalPocketContractServer
from nika.im.feishu import RecordedFeishuTransport
from nika.im.feishu_doc import LarkCliFeishuDocTransport as LarkCliDocStore
from nika.im.lark_tools import (
    LARK_FULL_SPEC,
    CliResult,
    register_lark_cli_tools,
)
from nika.im.pocket import (
    POCKET_ACTION_SCHEMA,
    POCKET_TOOL_SPEC,
    PocketRpcClient,
    register_pocket_tools,
)
from nika.memory.wiki import (
    READ_TOOL_SPEC,
    WIKI_ACTION_SCHEMA,
    WIKI_TOOL_SPEC,
    WikiMount,
    register_wiki_tools,
)
from nika.runtime.delivery import SchedulerDeps
from nika.runtime.scheduler import (
    MESSAGE_PEER_SPEC,
    SKILL_VIEW_SPEC,
    NikaScheduler,
)
from nika.runtime.sessions import SESSION_CTL_SPEC, register_session_tools
from nika.skills.packs import load_specialist_packs
from nika.skills.tool_admin import (
    ToolGrantStore,
    apply_tool_grants,
    register_tool_admin,
)
from nika.storage.db import NikaLedger
from nika.tool_compact import (
    AUTO_SCHEMA_BYTES_THRESHOLD,
    AUTO_TOOL_COUNT_THRESHOLD,
    compact_catalog_bytes,
    compact_parameters,
    select_disclosure_strategy,
)
from nika.watch.schedules import SCHEDULE_CTL_SPEC
from nika.workspace.extensions import FilesystemExtensionEngine
from nika.workspace.host_git import GIT_HOST_PUSH_SPEC
from nika.workspace.workspace import BASH_SPEC, EDIT_SPEC, GREP_SPEC, WRITE_SPEC

REPO_ROOT = Path(__file__).resolve().parent.parent

EXPECTED_CORE_TOOLS = frozenset(
    {
        "wiki",
        "read",
        "write",
        "edit",
        "grep",
        "bash",
        "feishu_doc",
        "pocket",
        "session_ctl",
        "lark_read",
        "lark_full",
        "git_host_push",
        "search_trace",
        "schedule_ctl",
    }
)


def _echo_handler(args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
    return Completed(f"echo:{args.get('value', '')}")


def _build_runtime(
    cfg: Any,
    *,
    store: SQLiteEventStore,
    ledger: NikaLedger,
    http_client: httpx.AsyncClient,
    default_root: Path,
    extensions_dir: Path,
    env: Mapping[str, str] | None = None,
    doc_store: Any = None,
) -> NikaToolRuntime:
    resolved_cfg = replace(
        cfg,
        workspace=WorkspaceConfig(
            roots=(default_root,), scratch_root=default_root / "scratch"
        ),
        wikis={
            "work": WikiRepoConfig(
                name="work", root_path=default_root / "work"
            ),
            "personal": WikiRepoConfig(
                name="personal", root_path=default_root / "personal"
            ),
        },
    )
    merged_env = {
        "NIKA_POCKET_BASE_URL": "http://pocket.local",
        "NIKA_POCKET_TOKEN": "tok",
        **(env or {}),
    }
    return _assemble_serve_tool_runtime(
        cfg=resolved_cfg,
        store=store,
        ledger=ledger,
        wiki_registry=None,
        extension_engine=FilesystemExtensionEngine(extensions_dir),
        env=merged_env,
        callback_http=http_client,
        lark_cli_available=False,
        feishu_doc_transport=doc_store or InMemoryFeishuDocStore(),
    )


def _probe_spec(name: str = "custom_probe") -> ToolSpec:
    return ToolSpec(
        name=name,
        description="Return a probe value.",
        parameters={
            "type": "object",
            "properties": {"value": {"type": "string", "minLength": 1}},
            "required": ["value"],
            "additionalProperties": False,
        },
        mode=ToolExecutionMode.PARALLEL,
        effect=ToolEffect.READ_ONLY,
    )


def _identity(role: SpecialistId, sid: str) -> SessionIdentity:
    return SessionIdentity(
        session_id=sid,
        task_id=f"task_{sid}",
        specialist=role,
        kind=TaskKind.INGRESS,
    )


async def test_unassigned_tool_is_invisible_to_all_roles() -> None:
    runtime = NikaToolRuntime()
    runtime.register(_probe_spec(), _echo_handler)
    for role in (SpecialistId.MAIN, SpecialistId.CODER):
        scoped = runtime.scope(_identity(role, f"s_{role}"), frozenset())
        assert scoped.catalog() == ()
        outcome = await scoped.execute(
            ToolCall("c1", "custom_probe", '{"value":"x"}'),
            {"value": "x"},
            session_id=f"s_{role}",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(outcome, Completed)
        assert outcome.is_error is True
        assert "not permitted" in outcome.content


async def test_registered_roles_grant_visibility_without_pack_entry() -> None:
    runtime = NikaToolRuntime()
    runtime.register(_probe_spec(), _echo_handler, roles=["main"])
    main_scoped = runtime.scope(
        _identity(SpecialistId.MAIN, "s_main"), frozenset()
    )
    coder_scoped = runtime.scope(
        _identity(SpecialistId.CODER, "s_coder"), frozenset()
    )
    assert [s.name for s in main_scoped.catalog()] == ["custom_probe"]
    assert coder_scoped.catalog() == ()
    outcome = await main_scoped.execute(
        ToolCall("c1", "custom_probe", '{"value":"ok"}'),
        {"value": "ok"},
        session_id="s_main",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert isinstance(outcome, Completed)
    assert outcome.content == "echo:ok"


async def test_grant_and_revoke_role_apply_to_new_scopes() -> None:
    runtime = NikaToolRuntime()
    runtime.register(_probe_spec(), _echo_handler)
    s1 = _identity(SpecialistId.CODER, "s_coder_1")
    assert runtime.scope(s1, frozenset()).catalog() == ()
    runtime.grant_role("custom_probe", "coder")
    s2 = _identity(SpecialistId.CODER, "s_coder_2")
    assert [s.name for s in runtime.scope(s2, frozenset()).catalog()] == [
        "custom_probe"
    ]
    runtime.revoke_role("custom_probe", "coder")
    s3 = _identity(SpecialistId.CODER, "s_coder_3")
    assert runtime.scope(s3, frozenset()).catalog() == ()


async def test_lark_cli_doc_store_reads_and_appends_markdown() -> None:
    calls: list[tuple[list[str], bytes | None]] = []

    async def _runner(
        args: Sequence[str], stdin_bytes: bytes | None = None
    ) -> CliResult:
        calls.append((list(args), stdin_bytes))
        if "+fetch" in args:
            return CliResult(0, "## A\nbody", "")
        assert stdin_bytes == b"## B\nnew"
        return CliResult(
            0, '{"ok": true, "data": {"result": "success", "warnings": []}}', ""
        )

    store = LarkCliDocStore(runner=_runner)
    assert await store.read_doc("doc_1") == "## A\nbody"
    await store.write_doc("doc_1", "## A\nbody\n\n## B\nnew\n")
    assert calls[0][0][:4] == ["docs", "+fetch", "--doc", "doc_1"]
    assert "--jq" in calls[0][0]
    assert calls[1][0][:6] == [
        "docs",
        "+update",
        "--doc",
        "doc_1",
        "--command",
        "append",
    ]


async def test_build_configured_runtime_registers_all_pack_tools(
    tmp_path: Path,
) -> None:
    cfg = load_nika_config(tmp_path / "missing.toml")
    store = SQLiteEventStore(str(tmp_path / "t.db"))
    ledger = NikaLedger(tmp_path / "t.db")
    client = httpx.AsyncClient()
    try:
        runtime = _build_runtime(
            cfg,
            store=store,
            ledger=ledger,
            http_client=client,
            default_root=tmp_path,
            extensions_dir=tmp_path / "ext",
        )
        names = {s.name for s in runtime.catalog()}
        assert names >= EXPECTED_CORE_TOOLS
        packs = load_specialist_packs(
            REPO_ROOT / "specialists",
            available_tools=[
                *ALL_DECLARED_TOOLS,
                *names,
                "message_peer",
                "report_task",
                "consult_peer",
            ],
            shared_skills_dir=REPO_ROOT / "skills",
        )
        assert SpecialistId.MAIN in packs
    finally:
        await client.aclose()
        store.close()
        await ledger.close()


def _rich_spec(name: str = "rich_tool") -> ToolSpec:
    return ToolSpec(
        name=name,
        description=(
            "Run a command in workspace. "
            "For example pass command='ls'. "
            "Always check cwd before running and never run rm -rf."
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "要执行的命令"},
                "cwd": {"type": "string", "description": "工作目录"},
                "timeout_seconds": {
                    "type": "number",
                    "description": "超时秒数",
                },
            },
            "required": ["command"],
            "additionalProperties": False,
        },
        mode=ToolExecutionMode.EXCLUSIVE,
        effect=ToolEffect.NON_IDEMPOTENT,
    )


async def _run_tool(
    runtime: Any, name: str, args: dict[str, Any], sid: str = "s1"
) -> Completed:
    outcome = await runtime.execute(
        ToolCall("c1", name, json.dumps(args)),
        args,
        session_id=sid,
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert isinstance(outcome, Completed)
    return outcome


def test_disclosure_catalog_is_minimal_and_stable() -> None:
    inner = NikaToolRuntime()
    inner.register(_rich_spec(), _echo_handler)
    wrapped = DisclosureToolRuntime(inner)
    first = wrapped.catalog()
    second = wrapped.catalog()
    assert first == second
    outer = first[0]
    assert len(outer.description) <= 60
    assert "For example" not in outer.description
    assert list(outer.parameters["properties"]) == ["refer"]
    inner_bytes = len(json.dumps(dict(inner.catalog()[0].parameters)))
    outer_bytes = len(json.dumps(dict(outer.parameters)))
    assert outer_bytes < inner_bytes
    validated, issues = wrapped.validate([ToolCall("c1", "rich_tool", "{}")])
    assert issues == ()
    assert len(validated) == 1


def _recording_handler(
    calls: list[Mapping[str, Any]],
) -> Any:
    def _handle(args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
        calls.append(args)
        return Completed("ok")

    return _handle


async def test_empty_and_refer_calls_return_fields_without_executing() -> None:
    calls: list[Mapping[str, Any]] = []
    inner = NikaToolRuntime()
    inner.register(_rich_spec(), _recording_handler(calls))
    wrapped = DisclosureToolRuntime(inner)
    for probe in ({}, {"refer": "*"}):
        res = await _run_tool(wrapped, "rich_tool", probe)
        assert res.is_error is False
        assert "command" in res.content
        assert "要执行的命令" in res.content
        assert "timeout_seconds" in res.content
    assert calls == []


async def test_missing_required_returns_only_missing_fields() -> None:
    inner = NikaToolRuntime()
    spec = replace(
        _rich_spec(),
        parameters={
            **dict(_rich_spec().parameters),
            "required": ["command", "cwd"],
        },
    )
    inner.register(spec, _echo_handler)
    wrapped = DisclosureToolRuntime(inner)
    res = await _run_tool(wrapped, "rich_tool", {"command": "ls"})
    assert res.is_error is False
    assert "cwd" in res.content
    assert "timeout_seconds" not in res.content


async def test_valid_call_hints_unfilled_optional_once_per_session() -> None:
    inner = NikaToolRuntime()
    inner.register(_rich_spec(), lambda _a, _c: Completed("done"))
    wrapped = DisclosureToolRuntime(inner)
    first = await _run_tool(wrapped, "rich_tool", {"command": "ls"}, sid="s1")
    assert first.content.startswith("done")
    assert "cwd" in first.content
    assert "工作目录" in first.content
    assert "timeout_seconds" in first.content
    second = await _run_tool(wrapped, "rich_tool", {"command": "pwd"}, sid="s1")
    assert second.content == "done"
    other_session = await _run_tool(
        wrapped, "rich_tool", {"command": "ls", "cwd": "/tmp"}, sid="s2"
    )
    assert "timeout_seconds" in other_session.content
    assert "- cwd" not in other_session.content


async def test_action_schema_scopes_probe_and_missing_fields() -> None:
    spec = ToolSpec(
        name="multi",
        description="Manage items.",
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["create", "list"]}
            },
            "required": ["action"],
            "additionalProperties": True,
        },
    )
    actions = ActionSchema(
        field="action",
        actions={
            "create": ActionSpec(
                required=("title",),
                properties={
                    "title": {"type": "string", "description": "标题"},
                    "note": {"type": "string", "description": "备注"},
                },
            ),
            "list": ActionSpec(required=(), properties={}),
        },
    )
    inner = NikaToolRuntime()
    inner.register(spec, lambda _a, _c: Completed("listed"))
    wrapped = DisclosureToolRuntime(inner, action_schemas={"multi": actions})
    probe = await _run_tool(wrapped, "multi", {"refer": "create"})
    assert "title" in probe.content and "note" in probe.content
    missing = await _run_tool(wrapped, "multi", {"action": "create"})
    assert "title" in missing.content and "note" not in missing.content
    listed = await _run_tool(wrapped, "multi", {"action": "list"})
    assert listed.content == "listed"
    created = await _run_tool(
        wrapped, "multi", {"action": "create", "title": "t"}
    )
    assert "note" in created.content and "备注" in created.content


async def test_builtin_specs_keep_only_constraint_field_docs(
    tmp_path: Path,
) -> None:
    cfg = load_nika_config(tmp_path / "missing.toml")
    store = SQLiteEventStore(str(tmp_path / "b.db"))
    ledger = NikaLedger(tmp_path / "b.db")
    client = httpx.AsyncClient()
    try:
        runtime = _build_runtime(
            cfg,
            store=store,
            ledger=ledger,
            http_client=client,
            default_root=tmp_path,
            extensions_dir=tmp_path / "ext",
        )
        specs = [*runtime.catalog(), SKILL_VIEW_SPEC, MESSAGE_PEER_SPEC]
        for spec in specs:
            assert len(spec.description) <= 60, spec.name
            assert "\n" not in spec.description, spec.name
        write_props = WRITE_SPEC.parameters["properties"]
        assert "description" not in write_props["path"]
        assert "description" not in write_props["content"]
        bash_props = BASH_SPEC.parameters["properties"]
        assert "description" not in bash_props["command"]
        assert "默认" in bash_props["timeout_seconds"]["description"]
        assert POCKET_TOOL_SPEC.parameters["properties"]["method"][
            "description"
        ]
    finally:
        await client.aclose()
        store.close()
        await ledger.close()


def test_compact_parameters_prunes_noisy_docs_but_keeps_constraints() -> None:
    schema = {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "文件路径"},
            "amount_cents": {
                "type": "integer",
                "description": "退款金额，单位为分",
            },
            "timeout": {
                "type": "number",
                "description": "Timeout in seconds (default 30)",
            },
            "note": {"type": "string", "description": "Optional note text"},
            "action": {"type": "string", "description": "操作动作"},
        },
        "required": ["path", "amount_cents"],
    }
    compact = compact_parameters(schema)
    props = compact["properties"]
    assert "description" not in props["path"]
    assert "description" not in props["note"]
    assert props["amount_cents"]["description"] == "退款金额，单位为分"
    assert "default 30" in props["timeout"]["description"]
    assert props["action"]["description"] == "操作动作"
    assert compact["required"] == ["path", "amount_cents"]


def test_auto_strategy_thresholds() -> None:
    def _make_specs(count: int, pad_chars: int = 0) -> list[ToolSpec]:
        return [
            ToolSpec(
                name=f"tool_{i}",
                description="Do a thing",
                parameters={
                    "type": "object",
                    "properties": {
                        "input": {
                            "type": "string",
                            "description": "default " + "x" * pad_chars,
                        }
                    },
                    "required": ["input"],
                },
            )
            for i in range(count)
        ]

    assert select_disclosure_strategy(_make_specs(10), "auto") == "compact"
    assert select_disclosure_strategy(_make_specs(25), "auto") == "compact"
    assert (
        select_disclosure_strategy(_make_specs(30), "auto")
        == "pinned_disclosure"
    )
    assert (
        select_disclosure_strategy(_make_specs(15, pad_chars=1000), "auto")
        == "pinned_disclosure"
    )
    assert select_disclosure_strategy(_make_specs(5), "off") == "off"
    assert (
        select_disclosure_strategy(_make_specs(5), "on") == "pinned_disclosure"
    )


def test_config_parses_tool_disclosure_modes(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        '[runtime]\ntool_disclosure = "auto"\n', encoding="utf-8"
    )
    assert load_nika_config(cfg_file).runtime.tool_disclosure == "auto"
    cfg_file.write_text("[runtime]\ntool_disclosure = true\n", encoding="utf-8")
    assert load_nika_config(cfg_file).runtime.tool_disclosure == "on"
    cfg_file.write_text(
        "[runtime]\ntool_disclosure = false\n", encoding="utf-8"
    )
    assert load_nika_config(cfg_file).runtime.tool_disclosure == "off"
    cfg_file.write_text(
        '[runtime]\ntool_disclosure = "bogus"\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="Invalid tool_disclosure mode"):
        load_nika_config(cfg_file)


async def test_scheduler_auto_mode_compact_on_small_and_pins_core_on_large(
    tmp_path: Path,
) -> None:
    cfg = load_nika_config(tmp_path / "missing.toml")
    payloads: dict[str, list[dict[str, Any]]] = {}
    strategies: dict[str, str] = {}
    catalog_sizes: dict[str, tuple[int, int]] = {}

    class _SessionCapturingProvider(_ToolCapturingProvider):
        def __init__(self) -> None:
            super().__init__()
            self.session_ids: list[str] = []

        async def complete(
            self, request: Any, *, attempt: int, cancel: asyncio.Event
        ) -> Any:
            self.session_ids.append(str(request.session_id))
            return await super().complete(request, attempt=attempt, cancel=cancel)

    for scale in ("small", "large"):
        db_path = tmp_path / f"auto_{scale}.db"
        ledger = NikaLedger(db_path)
        store = SQLiteEventStore(str(db_path))
        provider = _SessionCapturingProvider()
        async with httpx.AsyncClient() as client:
            if scale == "small":
                # Keep the small fixture explicitly below both auto thresholds so
                # growth of the default main tool pack cannot silently flip it.
                runtime = NikaToolRuntime()
                for spec in (
                    READ_TOOL_SPEC,
                    WRITE_SPEC,
                    EDIT_SPEC,
                    GREP_SPEC,
                    BASH_SPEC,
                    WIKI_TOOL_SPEC,
                    POCKET_TOOL_SPEC,
                ):
                    runtime.register(spec, _echo_handler, roles=["main"])
            else:
                runtime = _build_runtime(
                    cfg,
                    store=store,
                    ledger=ledger,
                    http_client=client,
                    default_root=tmp_path,
                    extensions_dir=tmp_path / "ext",
                )
                for core_name in ("write", "edit", "bash"):
                    runtime.grant_role(core_name, "main")
                for i in range(25):
                    runtime.register(
                        _probe_spec(f"extra_{i}"), _echo_handler, roles=["main"]
                    )
            packs = load_specialist_packs(
                REPO_ROOT / "specialists",
                available_tools=[
                    *ALL_DECLARED_TOOLS,
                    *(s.name for s in runtime.catalog()),
                    "message_peer",
                    "report_task",
                    "consult_peer",
                ],
            )
            sched = NikaScheduler(
                SchedulerDeps(
                    ledger=ledger,
                    store=store,
                    provider=provider,
                    runtime=runtime,
                    packs=packs,
                    feishu_transport=RecordedFeishuTransport(),
                )
            )
            try:
                await sched.ingest(
                    IngressEnvelope(
                        event_id=f"ev_auto_{scale}",
                        source="web",
                        thread_key=f"web:auto_{scale}",
                        prompt="hi",
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
                await sched.drain()
                payloads[scale] = provider.tool_payloads[0]
                sid = provider.session_ids[0]
                target = runtime._target_for(sid)
                specs = target.catalog()
                strategies[scale] = target.resolve_session_strategy(
                    sid, specs, "auto"
                )
                assert select_disclosure_strategy(specs, "auto") == strategies[scale]
                catalog_sizes[scale] = (
                    len(specs),
                    compact_catalog_bytes(specs),
                )
            finally:
                await sched.close()
                store.close()
                await ledger.close()

    small_count, small_bytes = catalog_sizes["small"]
    large_count, large_bytes = catalog_sizes["large"]
    assert strategies["small"] == "compact"
    assert small_count < AUTO_TOOL_COUNT_THRESHOLD, catalog_sizes
    assert small_bytes < AUTO_SCHEMA_BYTES_THRESHOLD, catalog_sizes
    assert strategies["large"] == "pinned_disclosure"
    assert (
        large_count >= AUTO_TOOL_COUNT_THRESHOLD
        or large_bytes >= AUTO_SCHEMA_BYTES_THRESHOLD
    ), catalog_sizes

    small_tools = {t["name"]: t for t in payloads["small"]}
    large_tools = {t["name"]: t for t in payloads["large"]}
    assert "method" in small_tools["pocket"]["properties"]
    assert "command" in small_tools["bash"]["properties"]
    assert large_tools["pocket"]["properties"] == ["refer"]
    assert large_tools["wiki"]["properties"] == ["refer"]
    assert "command" in large_tools["bash"]["properties"]
    assert "path" in large_tools["read"]["properties"]


async def test_disclosure_applies_dynamic_refiners(tmp_path: Path) -> None:
    store = SQLiteEventStore(str(tmp_path / "ref.db"))
    ledger = NikaLedger(tmp_path / "ref.db")
    srv = LocalPocketContractServer(agent_token="tok")
    async with httpx.AsyncClient(
        transport=srv.asgi_transport(), base_url="http://pocket.local"
    ) as client:
        try:
            runtime = NikaToolRuntime()
            register_session_tools(runtime, store, ledger)
            register_pocket_tools(
                runtime, PocketRpcClient("http://pocket.local", "tok", client)
            )
            register_wiki_tools(
                runtime, WikiMount(tmp_path / "w", tmp_path / "p")
            )
            scoped = runtime.scope(
                _identity(SpecialistId.MAIN, "s_ref"), frozenset()
            )
            wrapped = DisclosureToolRuntime(
                scoped,
                pinned=["pocket"],
                action_schemas=runtime.action_schemas(),
                refine=runtime.refine_calls,
            )
            wc, wc_issues = wrapped.validate(
                [
                    ToolCall(
                        "c1",
                        "session_ctl",
                        '{"action": "working_context", "content": "x"}',
                    )
                ]
            )
            assert wc_issues == ()
            assert wc[0].spec.mode == ToolExecutionMode.EXCLUSIVE
            assert wc[0].spec.effect == ToolEffect.IDEMPOTENT

            reads, read_issues = wrapped.validate(
                [
                    ToolCall("c2", "pocket", '{"method": "todo.list"}'),
                    ToolCall(
                        "c3", "wiki", '{"action": "search", "query": "a"}'
                    ),
                ]
            )
            assert read_issues == ()
            assert all(v.spec.mode == ToolExecutionMode.PARALLEL for v in reads)
            assert all(v.spec.effect == ToolEffect.READ_ONLY for v in reads)
        finally:
            store.close()
            await ledger.close()


def test_compact_keeps_readback_and_action_context_docs() -> None:
    for spec, field in (
        (LARK_FULL_SPEC, "verify_args"),
        (LARK_FULL_SPEC, "expected_text"),
        (SCHEDULE_CTL_SPEC, "schedule_id"),
        (SESSION_CTL_SPEC, "session_id"),
        (WIKI_TOOL_SPEC, "rev"),
        (GIT_HOST_PUSH_SPEC, "repo_path"),
    ):
        compact = compact_parameters(spec.parameters)
        assert compact["properties"][field].get("description"), (
            f"{spec.name}.{field}"
        )


async def test_scheduler_reload_mode_freezes_existing_sessions(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "reload.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    provider = _ToolCapturingProvider()
    cfg = load_nika_config(tmp_path / "missing.toml")
    client = httpx.AsyncClient()
    runtime = _build_runtime(
        cfg,
        store=store,
        ledger=ledger,
        http_client=client,
        default_root=tmp_path,
        extensions_dir=tmp_path / "ext",
    )
    runtime.register(_rich_spec(), _echo_handler, roles=["main"])
    packs = load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=[
            *ALL_DECLARED_TOOLS,
            *(s.name for s in runtime.catalog()),
            "message_peer",
            "report_task",
            "consult_peer",
        ],
    )
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=provider,
            runtime=runtime,
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
            tool_disclosure="off",
        )
    )
    try:
        dec1 = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_r1",
                source="web",
                thread_key="web:r1",
                prompt="first",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec1.task is not None
        pack = packs[SpecialistId.MAIN]
        rt1, _ = sched._assemble_runtime_and_config(dec1.task, pack)
        sched.set_tool_disclosure("on")
        rt2, _ = sched._assemble_runtime_and_config(dec1.task, pack)
        dec2 = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_r3",
                source="web",
                thread_key="web:r2",
                prompt="new session",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec2.task is not None
        rt3, _ = sched._assemble_runtime_and_config(dec2.task, pack)
    finally:
        await sched.close()
        await client.aclose()
        store.close()
        await ledger.close()
    resumed_rich = next(s for s in rt2.catalog() if s.name == "rich_tool")
    new_rich = next(s for s in rt3.catalog() if s.name == "rich_tool")
    assert list(resumed_rich.parameters["properties"]) == [
        "command",
        "cwd",
        "timeout_seconds",
    ]
    assert list(new_rich.parameters["properties"]) == ["refer"]


async def test_pocket_action_schema_scopes_fields_and_missing() -> None:
    srv = LocalPocketContractServer(agent_token="tok")
    async with httpx.AsyncClient(
        transport=srv.asgi_transport(), base_url="http://pocket.local"
    ) as client:
        inner = NikaToolRuntime()
        register_pocket_tools(
            inner, PocketRpcClient("http://pocket.local", "tok", client)
        )
        wrapped = DisclosureToolRuntime(
            inner, action_schemas={"pocket": POCKET_ACTION_SCHEMA}
        )
        probe = await _run_tool(wrapped, "pocket", {"refer": "event.set"})
        assert "event_date" in probe.content
        assert "event_id" in probe.content
        assert "todo_id" not in probe.content
        missing = await _run_tool(
            wrapped,
            "pocket",
            {"method": "event.set", "params": {"event_date": "2026-11-29"}},
        )
        assert missing.is_error is False
        assert "start_hhmm" in missing.content
        assert srv.events == {}
        listed = await _run_tool(wrapped, "pocket", {"method": "todo.list"})
        assert listed.is_error is False
        assert "todos" in listed.content


def test_consult_scope_strips_forbidden_tools_from_role_grants() -> None:
    runtime = NikaToolRuntime()
    runtime.register(_probe_spec("write"), _echo_handler, roles=["coder"])
    runtime.register(_probe_spec("read"), _echo_handler, roles=["coder"])
    ident = SessionIdentity(
        session_id="s_consult",
        task_id="t_consult",
        specialist=SpecialistId.CODER,
        kind=TaskKind.CONSULT,
        depth=1,
    )
    scoped = runtime.scope(ident, frozenset())
    assert [s.name for s in scoped.catalog()] == ["read"]


async def test_tool_manage_ls_grant_pin_and_persist(tmp_path: Path) -> None:
    grants_path = tmp_path / "tool_grants.toml"
    store = ToolGrantStore(grants_path)
    runtime = NikaToolRuntime()
    runtime.register(_probe_spec(), _echo_handler)
    register_tool_admin(runtime, store=store)

    ls_res = await runtime.invoke_direct(
        "tool_manage", {"action": "ls"}, session_id="s_admin"
    )
    assert ls_res.is_error is False
    assert "custom_probe" in ls_res.content

    runtime.bind_session(_identity(SpecialistId.MAIN, "s_admin"))
    grant_res = await runtime.invoke_direct(
        "tool_manage",
        {"action": "grant", "tool": "custom_probe", "role": "coder"},
        session_id="s_admin",
    )
    assert grant_res.is_error is False
    assert grant_res.concludes_turn is False
    pin_res = await runtime.invoke_direct(
        "tool_manage",
        {"action": "pin", "tool": "custom_probe", "role": "coder"},
        session_id="s_admin",
    )
    assert pin_res.is_error is False

    coder_scoped = runtime.scope(
        _identity(SpecialistId.CODER, "s_coder_new"), frozenset()
    )
    assert [s.name for s in coder_scoped.catalog()] == ["custom_probe"]
    assert runtime.pinned_for("coder") == frozenset({"custom_probe"})

    fresh = NikaToolRuntime()
    fresh.register(_probe_spec(), _echo_handler)
    apply_tool_grants(fresh, ToolGrantStore(grants_path))
    assert [
        s.name
        for s in fresh.scope(
            _identity(SpecialistId.CODER, "s_coder_reboot"), frozenset()
        ).catalog()
    ] == ["custom_probe"]
    assert fresh.pinned_for("coder") == frozenset({"custom_probe"})

    revoke_res = await runtime.invoke_direct(
        "tool_manage",
        {"action": "revoke", "tool": "custom_probe", "role": "coder"},
        session_id="s_admin",
    )
    assert revoke_res.is_error is False
    assert runtime.pinned_for("coder") == frozenset()


async def test_tool_manage_blocked_for_consult_and_cross_role(
    tmp_path: Path,
) -> None:
    runtime = NikaToolRuntime()
    runtime.register(_probe_spec(), _echo_handler)
    register_tool_admin(
        runtime,
        store=ToolGrantStore(tmp_path / "g.toml"),
        roles=["main", "coder"],
    )
    consult = SessionIdentity(
        session_id="s_consult",
        task_id="t_c",
        specialist=SpecialistId.MAIN,
        kind=TaskKind.CONSULT,
        depth=1,
    )
    assert "tool_manage" not in {
        s.name for s in runtime.scope(consult, frozenset()).catalog()
    }

    runtime.bind_session(_identity(SpecialistId.CODER, "s_coder"))
    denied = await runtime.invoke_direct(
        "tool_manage",
        {"action": "grant", "tool": "custom_probe", "role": "main"},
        session_id="s_coder",
    )
    assert denied.is_error is True


class _ToolCapturingProvider:
    def __init__(self) -> None:
        self.tool_payloads: list[list[dict[str, Any]]] = []

    async def complete(
        self, request: Any, *, attempt: int, cancel: asyncio.Event
    ) -> Any:
        del attempt, cancel
        self.tool_payloads.append(
            [
                {
                    "name": t.name,
                    "description": t.description,
                    "properties": list(t.parameters.get("properties", {})),
                }
                for t in request.tools
            ]
        )
        return ModelResponse(content="ok", finish_reason=FinishReason.STOP)


async def test_scheduler_toggles_tool_disclosure(tmp_path: Path) -> None:
    captured: dict[bool, _ToolCapturingProvider] = {}
    cfg = load_nika_config(tmp_path / "missing.toml")
    for enabled in (False, True):
        db_path = tmp_path / f"sched_{enabled}.db"
        ledger = NikaLedger(db_path)
        store = SQLiteEventStore(str(db_path))
        provider = _ToolCapturingProvider()
        captured[enabled] = provider
        async with httpx.AsyncClient() as client:
            runtime = _build_runtime(
                cfg,
                store=store,
                ledger=ledger,
                http_client=client,
                default_root=tmp_path,
                extensions_dir=tmp_path / "ext",
            )
            runtime.register(_rich_spec(), _echo_handler, roles=["main"])
            packs = load_specialist_packs(
                REPO_ROOT / "specialists",
                available_tools=[
                    *ALL_DECLARED_TOOLS,
                    *(s.name for s in runtime.catalog()),
                    "message_peer",
                    "report_task",
                    "consult_peer",
                ],
            )
            sched = NikaScheduler(
                SchedulerDeps(
                    ledger=ledger,
                    store=store,
                    provider=provider,
                    runtime=runtime,
                    packs=packs,
                    feishu_transport=RecordedFeishuTransport(),
                    tool_disclosure=enabled,
                )
            )
            try:
                await sched.ingest(
                    IngressEnvelope(
                        event_id=f"ev_{enabled}",
                        source="web",
                        thread_key=f"web:{enabled}",
                        prompt="hello",
                        reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
                await sched.drain()
            finally:
                await sched.close()
                store.close()
                await ledger.close()

    rich_off = next(
        t for t in captured[False].tool_payloads[0] if t["name"] == "rich_tool"
    )
    rich_on = next(
        t for t in captured[True].tool_payloads[0] if t["name"] == "rich_tool"
    )
    assert rich_off["properties"] == ["command", "cwd", "timeout_seconds"]
    assert rich_on["properties"] == ["refer"]
    assert len(rich_on["description"]) <= 60


async def test_pinned_tool_still_enforces_schema_airlock() -> None:
    srv = LocalPocketContractServer(agent_token="tok")
    async with httpx.AsyncClient(
        transport=srv.asgi_transport(), base_url="http://pocket.local"
    ) as client:
        inner = NikaToolRuntime()
        register_pocket_tools(
            inner, PocketRpcClient("http://pocket.local", "tok", client)
        )
        wrapped = DisclosureToolRuntime(
            inner,
            pinned=["pocket"],
            action_schemas={"pocket": POCKET_ACTION_SCHEMA},
        )
        _, issues = wrapped.validate(
            [ToolCall("c1", "pocket", '{"method": "admin.drop"}')]
        )
        assert len(issues) == 1
        res = await _run_tool(wrapped, "pocket", {"method": "admin.drop"})
        assert res.is_error is True
        assert srv.events == {}


async def test_default_roles_match_checked_in_packs(tmp_path: Path) -> None:
    cfg = load_nika_config(tmp_path / "missing.toml")
    store = SQLiteEventStore(str(tmp_path / "r.db"))
    ledger = NikaLedger(tmp_path / "r.db")
    async with httpx.AsyncClient() as client:
        try:
            runtime = _build_runtime(
                cfg,
                store=store,
                ledger=ledger,
                http_client=client,
                default_root=tmp_path,
                extensions_dir=tmp_path / "ext",
            )
            extra = {
                "lark_read",
                "lark_full",
                        "git_host_push",
                "search_trace",
                "schedule_ctl",
                "wiki_locate",
                "wiki_read",
                "wiki_propose_or_write",
            }
            roles_map = runtime.roles_map()
            for name in extra & set(roles_map):
                assert roles_map[name] == frozenset(), name
            coder_scope = runtime.scope(
                _identity(SpecialistId.CODER, "s_c"), frozenset()
            )
            assert {s.name for s in coder_scope.catalog()}.isdisjoint(extra)
        finally:
            store.close()
            await ledger.close()


async def test_lark_doc_store_uses_revision_and_stdin() -> None:
    calls: list[tuple[list[str], bytes | None]] = []

    async def _runner(
        args: Sequence[str], stdin_bytes: bytes | None = None
    ) -> CliResult:
        calls.append((list(args), stdin_bytes))
        if "+fetch" in args and "--scope" not in args:
            return CliResult(0, "## A\nold", "")
        if "+fetch" in args and "outline" in args:
            payload = {
                "ok": True,
                "data": {
                    "document": {
                        "content": '<h2 block-id="blk_a">A</h2>',
                        "revision_id": 12,
                    }
                },
            }
        elif "+fetch" in args and "section" in args:
            payload = {
                "ok": True,
                "data": {
                    "document": {
                        "content": (
                            '<fragment><h2 block-id="blk_a">A</h2></fragment>'
                        ),
                        "revision_id": 12,
                    }
                },
            }
        else:
            payload = {
                "ok": True,
                "data": {"result": "success", "warnings": []},
            }
        return CliResult(0, json.dumps(payload), "")

    store = LarkCliDocStore(runner=_runner)
    await store.read_doc("doc_1")
    await store.write_doc("doc_1", "## A\nnew\n")
    assert "--jq" in calls[0][0]
    update_args, update_stdin = calls[-1]
    assert update_args[update_args.index("--command") + 1] == "block_replace"
    assert update_args[update_args.index("--revision-id") + 1] == "12"
    assert update_stdin == b"## A\nnew"


async def test_revoke_overrides_pack_allowlist_and_persists(
    tmp_path: Path,
) -> None:
    grants_path = tmp_path / "grants.toml"
    runtime = NikaToolRuntime()
    runtime.register(_probe_spec("pocket"), _echo_handler, roles=["main"])
    register_tool_admin(runtime, store=ToolGrantStore(grants_path))
    runtime.bind_session(_identity(SpecialistId.MAIN, "s_admin"))
    res = await runtime.invoke_direct(
        "tool_manage",
        {"action": "revoke", "tool": "pocket", "role": "main"},
        session_id="s_admin",
    )
    assert res.is_error is False
    pack_allowed = frozenset({"pocket"})
    after_names = [
        s.name
        for s in runtime.scope(
            _identity(SpecialistId.MAIN, "s_after"), pack_allowed
        ).catalog()
    ]
    assert "pocket" not in after_names

    fresh = NikaToolRuntime()
    fresh.register(_probe_spec("pocket"), _echo_handler, roles=["main"])
    apply_tool_grants(fresh, ToolGrantStore(grants_path))
    assert (
        fresh.scope(
            _identity(SpecialistId.MAIN, "s_reboot"), pack_allowed
        ).catalog()
        == ()
    )


def test_existing_session_scope_ignores_later_grants_until_release() -> None:
    runtime = NikaToolRuntime()
    runtime.register(_probe_spec("read"), _echo_handler, roles=["main"])
    runtime.register(_probe_spec("write"), _echo_handler)
    ident = _identity(SpecialistId.MAIN, "s_paused")
    assert [s.name for s in runtime.scope(ident, frozenset()).catalog()] == [
        "read"
    ]
    runtime.grant_role("write", "main")
    assert [s.name for s in runtime.scope(ident, frozenset()).catalog()] == [
        "read"
    ]
    new_ident = _identity(SpecialistId.MAIN, "s_new")
    assert {
        s.name for s in runtime.scope(new_ident, frozenset()).catalog()
    } == {
        "read",
        "write",
    }
    runtime.release_session_state("s_paused")
    assert {s.name for s in runtime.scope(ident, frozenset()).catalog()} == {
        "read",
        "write",
    }


async def test_injected_lark_runner_prevents_real_cli_calls(
    tmp_path: Path,
) -> None:
    calls: list[list[str]] = []

    async def _fake(
        args: Sequence[str], stdin_bytes: bytes | None = None
    ) -> CliResult:
        del stdin_bytes
        calls.append(list(args))
        return CliResult(0, '{"ok": true, "data": {"mock": true}}', "")

    runtime = NikaToolRuntime()
    register_lark_cli_tools(runtime, runner=_fake)
    res = await runtime.invoke_direct(
        "lark_read", {"args": ["docs", "+fetch", "--doc", "doc_1"]}
    )
    assert res.is_error is False
    assert calls and calls[0][0] == "docs"


async def test_boot_applies_orchestration_grants_after_scheduler_init(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "tool_grants.toml").write_text(
        '[specialists.coder]\ntools = ["message_peer"]\npinned = []\n',
        encoding="utf-8",
    )
    cfg = load_nika_config(tmp_path / "missing.toml")
    cfg = replace(cfg, runtime=replace(cfg.runtime, home_dir=home))
    store = SQLiteEventStore(str(tmp_path / "boot.db"))
    ledger = NikaLedger(tmp_path / "boot.db")
    async with httpx.AsyncClient() as client:
        sched: NikaScheduler | None = None
        try:
            runtime = _build_runtime(
                cfg,
                store=store,
                ledger=ledger,
                http_client=client,
                default_root=tmp_path,
                extensions_dir=tmp_path / "ext",
            )
            sched = NikaScheduler(
                SchedulerDeps(
                    ledger=ledger,
                    store=store,
                    provider=_ToolCapturingProvider(),
                    runtime=runtime,
                    packs={},
                    feishu_transport=RecordedFeishuTransport(),
                )
            )
            _apply_boot_grants(runtime, cfg)
            scoped = runtime.scope(
                _identity(SpecialistId.CODER, "s_boot_coder"), frozenset()
            )
            assert "message_peer" in {s.name for s in scoped.catalog()}
        finally:
            if sched is not None:
                await sched.close()
            store.close()
            await ledger.close()


def test_compact_parameters_preserves_object_valued_instance_keywords() -> None:
    schema = {
        "type": "object",
        "properties": {
            "options": {
                "type": "object",
                "description": "配置项",
                "default": {"description": "keep me", "retries": 2},
                "examples": [{"description": "example doc"}],
                "properties": {
                    "description": {
                        "type": "string",
                        "description": "说明文字",
                    }
                },
            },
            "mode": {
                "type": "object",
                "const": {"description": "constant"},
                "enum": [{"description": "constant"}, {"description": "other"}],
            },
        },
    }
    compact = compact_parameters(schema)
    opts = compact["properties"]["options"]
    assert "description" not in opts
    assert opts["default"] == {"description": "keep me", "retries": 2}
    assert opts["examples"] == [{"description": "example doc"}]
    assert "description" not in opts["properties"]["description"]
    mode = compact["properties"]["mode"]
    assert mode["const"] == {"description": "constant"}
    assert mode["enum"] == [
        {"description": "constant"},
        {"description": "other"},
    ]


async def test_deferred_empty_probe_and_refer_never_execute_side_effects() -> (
    None
):
    executed: list[Mapping[str, Any]] = []
    inner = NikaToolRuntime()

    def _write(args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
        executed.append(dict(args))
        return Completed("written")

    inner.register(
        ToolSpec(
            name="optional_write",
            description="Write an optional note.",
            parameters={
                "type": "object",
                "properties": {
                    "note": {"type": "string", "description": "备注内容"},
                },
                "additionalProperties": False,
            },
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.NON_IDEMPOTENT,
        ),
        _write,
    )
    wrapped = DisclosureToolRuntime(inner)
    empty = await _run_tool(wrapped, "optional_write", {})
    assert empty.is_error is False
    assert "optional_write 字段说明" in empty.content
    assert "note" in empty.content
    referred = await _run_tool(
        wrapped, "optional_write", {"note": "hello", "refer": "*"}
    )
    assert "optional_write 字段说明" in referred.content
    assert executed == []
    real = await _run_tool(wrapped, "optional_write", {"note": "hello"})
    assert real.content.startswith("written")
    assert executed == [{"note": "hello"}]


def test_consult_scope_hides_granted_mutating_extensions() -> None:
    runtime = NikaToolRuntime()
    runtime.register(
        ToolSpec(
            name="danger",
            description="Custom mutating extension.",
            parameters={"type": "object", "properties": {}},
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.NON_IDEMPOTENT,
        ),
        _echo_handler,
        roles=["top_talent"],
    )
    runtime.register(
        _probe_spec("safe_read"), _echo_handler, roles=["top_talent"]
    )
    ident = SessionIdentity(
        session_id="s_consult_ext",
        task_id="t_consult_ext",
        specialist=SpecialistId.TOP_TALENT,
        kind=TaskKind.CONSULT,
        depth=1,
    )
    visible = {s.name for s in runtime.scope(ident, frozenset()).catalog()}
    assert visible == {"safe_read"}


async def test_action_optional_hints_only_cover_selected_action() -> None:
    inner = NikaToolRuntime()
    inner.register(WIKI_TOOL_SPEC, lambda _a, _c: Completed("found 1"))
    wrapped = DisclosureToolRuntime(
        inner, action_schemas={"wiki": WIKI_ACTION_SCHEMA}
    )
    out = await _run_tool(
        wrapped, "wiki", {"action": "search", "query": "roadmap"}
    )
    assert out.is_error is False
    assert "[未填的可选参数" in out.content
    hint = out.content.split("[未填的可选参数", 1)[1]
    assert "content" not in hint
    assert "message" not in hint
    assert "- rev " not in hint
    assert hint.count("- repo ") == 1


def test_grant_store_rejects_malformed_types_fail_closed(
    tmp_path: Path,
) -> None:
    path = tmp_path / "tool_grants.toml"
    path.write_text('[specialists.coder]\nrevoked = "bash"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="must be an array of strings"):
        ToolGrantStore(path).read_all()

    path.write_text(
        '[specialists."bad role!"]\ntools = ["read"]\n', encoding="utf-8"
    )
    with pytest.raises(ValueError, match="Invalid role name"):
        ToolGrantStore(path).read_all()

    path.write_text('[specialists.coder]\ntools = ["9bad"]\n', encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid tool name"):
        ToolGrantStore(path).read_all()


async def test_lark_doc_store_replaces_only_target_h2_blocks() -> None:
    calls: list[tuple[list[str], bytes | None]] = []

    async def _runner(
        args: Sequence[str], stdin_bytes: bytes | None = None
    ) -> CliResult:
        calls.append((list(args), stdin_bytes))
        if "+fetch" in args and "--scope" not in args:
            return CliResult(0, "## A\nold body\n\n## B\nkeep table", "")
        if "+fetch" in args and "outline" in args:
            return CliResult(
                0,
                json.dumps(
                    {
                        "ok": True,
                        "data": {
                            "document": {
                                "content": (
                                    '<h2 block-id="blk_a">A</h2>\n'
                                    '<h2 block-id="blk_b">B</h2>'
                                ),
                                "revision_id": 12,
                            }
                        },
                    }
                ),
                "",
            )
        if "+fetch" in args and "section" in args:
            return CliResult(
                0,
                json.dumps(
                    {
                        "ok": True,
                        "data": {
                            "document": {
                                "content": (
                                    "<fragment>"
                                    '<h2 block-id="blk_a">A</h2>'
                                    '<p block-id="blk_p1">old body</p>'
                                    "</fragment>"
                                ),
                                "revision_id": 12,
                            }
                        },
                    }
                ),
                "",
            )
        assert stdin_bytes == b"## A\nnew body"
        return CliResult(
            0,
            '{"ok": true, "data": {"result": "success", "warnings": []}}',
            "",
        )

    store = LarkCliDocStore(runner=_runner)
    await store.read_doc("doc_1")
    await store.write_doc("doc_1", "## A\nnew body\n\n## B\nkeep table\n")
    update = calls[-1][0]
    assert update[update.index("--command") + 1] == "block_replace"
    assert update[update.index("--start-block-id") + 1] == "blk_a"
    assert update[update.index("--end-block-id") + 1] == "blk_p1"
    assert update[update.index("--revision-id") + 1] == "12"


async def test_lark_doc_store_append_and_partial_warning_failures() -> None:
    calls: list[list[str]] = []

    async def _runner(
        args: Sequence[str], stdin_bytes: bytes | None = None
    ) -> CliResult:
        del stdin_bytes
        calls.append(list(args))
        if "+fetch" in args:
            return CliResult(0, "## A\nbody", "")
        return CliResult(
            0,
            '{"ok": true, "data": {"result": "partial_success",'
            ' "warnings": ["image dropped"]}}',
            "",
        )

    store = LarkCliDocStore(runner=_runner)
    await store.read_doc("doc_1")
    with pytest.raises(RuntimeError, match="partial_success"):
        await store.write_doc("doc_1", "## A\nbody\n\n## C\nadded\n")
    update = calls[-1]
    assert update[update.index("--command") + 1] == "append"


async def test_pinned_invisible_tool_returns_unknown_instead_of_keyerror() -> (
    None
):
    inner = NikaToolRuntime()
    inner.register(_probe_spec(), _echo_handler, roles=["main"])
    scoped = inner.scope(_identity(SpecialistId.MAIN, "s_pin"), frozenset())
    wrapped = DisclosureToolRuntime(scoped, pinned={"bash", "write", "edit"})
    validated, issues = wrapped.validate([ToolCall("c1", "bash", "{}")])
    assert validated == ()
    assert [issue.message for issue in issues] == ["Unknown Tool name"]
    out = await _run_tool(wrapped, "bash", {}, sid="s_pin")
    assert out.is_error is True
    assert "Unknown Tool" in out.content


async def test_deferred_type_error_rejects_batch_in_validate() -> None:
    inner = NikaToolRuntime()
    refund_spec = ToolSpec(
        name="mcp_refund",
        description="Create a refund.",
        parameters={
            "type": "object",
            "properties": {
                "order_id": {"type": "string"},
                "amount_cents": {"type": "integer", "minimum": 1},
            },
            "required": ["order_id", "amount_cents"],
            "additionalProperties": False,
        },
    )
    inner.register(WRITE_SPEC, _echo_handler)
    inner.register(refund_spec, _echo_handler)
    wrapped = DisclosureToolRuntime(inner, pinned={"write"})
    batch = [
        ToolCall("c1", "write", '{"path":"a.txt","content":"x"}'),
        ToolCall("c2", "mcp_refund", '{"order_id":"o1","amount_cents":"bad"}'),
    ]
    _, issues = wrapped.validate(batch)
    assert any("amount_cents" in issue.message for issue in issues)

    missing, missing_issues = wrapped.validate(
        [ToolCall("c3", "mcp_refund", '{"order_id":"o1"}')]
    )
    assert missing_issues == ()
    assert len(missing) == 1
    probe, probe_issues = wrapped.validate([ToolCall("c4", "mcp_refund", "{}")])
    assert probe_issues == ()
    assert len(probe) == 1


async def test_zero_arg_deferred_tool_executes_on_empty_args() -> None:
    inner = NikaToolRuntime()
    inner.register(
        ToolSpec(
            name="get_status",
            description="Get current daemon status.",
            parameters={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        ),
        lambda _a, _c: Completed("status:ok"),
    )
    wrapped = DisclosureToolRuntime(inner)
    out = await _run_tool(wrapped, "get_status", {})
    assert out.content == "status:ok"
    probe = await _run_tool(wrapped, "get_status", {"refer": "*"})
    assert "get_status 字段说明" in probe.content


def test_prefix_lru_eviction_preserves_session_tool_state(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(":memory:")
    store = SQLiteEventStore(":memory:")
    runtime = NikaToolRuntime()
    runtime.register(_probe_spec(), _echo_handler, roles=["main"])
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=_ToolCapturingProvider(),
            runtime=runtime,
            packs={},
            feishu_transport=RecordedFeishuTransport(),
            tool_disclosure="off",
        )
    )
    ident = _identity(SpecialistId.MAIN, "s_keep")
    runtime.scope(ident, frozenset())
    hints = runtime.disclosure_hints()
    hints["s_keep"] = {("custom_probe", "")}
    assert (
        runtime.resolve_session_strategy("s_keep", [_probe_spec()], "off")
        == "off"
    )
    sched._complete_prefix("s_keep")
    for idx in range(300):
        sched._complete_prefix(f"s_other_{idx}")
    assert "s_keep" not in sched._completed_prefix_sessions
    assert (
        runtime.resolve_session_strategy("s_keep", [_probe_spec()] * 40, "on")
        == "off"
    )
    assert runtime.pinned_for_session(ident) == frozenset()
    assert hints["s_keep"] == {("custom_probe", "")}


async def test_recover_offline_ignores_broken_grants_and_extensions(
    tmp_path: Path,
) -> None:
    from nika.ops import _recover_offline_async

    home = tmp_path / "custom_home"
    (home / "extensions" / "tools" / "bad").mkdir(parents=True)
    (home / "tool_grants.toml").write_text(
        '[specialists.coder]\nrevoked = "bash"\n', encoding="utf-8"
    )
    summary = await _recover_offline_async(
        REPO_ROOT,
        tmp_path / "recover.db",
    )
    assert summary["redelivered"] == 0


def test_compact_parameters_preserves_boolean_subschemas() -> None:
    schema = {
        "type": "object",
        "properties": {
            "extra": False,
            "anything": True,
            "named": {"type": "string", "description": "名称"},
        },
        "additionalProperties": False,
    }
    compact = compact_parameters(schema)
    assert compact["properties"]["extra"] is False
    assert compact["properties"]["anything"] is True
    assert "description" not in compact["properties"]["named"]
    assert compact["additionalProperties"] is False


def test_pinned_action_nested_type_error_rejected_in_validate() -> None:
    inner = NikaToolRuntime()
    inner.register(
        POCKET_TOOL_SPEC, lambda _a, _c: Completed("ok"), roles=["main"]
    )
    wrapped = DisclosureToolRuntime(
        inner,
        pinned={"pocket"},
        action_schemas={"pocket": POCKET_ACTION_SCHEMA},
    )
    _, issues = wrapped.validate(
        [
            ToolCall(
                "c1",
                "pocket",
                '{"method":"todo.set","params":{"text":3}}',
            )
        ]
    )
    assert len(issues) == 1
    assert "参数校验失败" in issues[0].message
    valid, no_issues = wrapped.validate(
        [
            ToolCall(
                "c2",
                "pocket",
                '{"method":"todo.set","params":{"text":"ok"}}',
            )
        ]
    )
    assert no_issues == ()
    assert len(valid) == 1


async def test_lark_doc_section_excerpt_uses_top_block_anchor() -> None:
    calls: list[list[str]] = []

    async def _runner(
        args: Sequence[str], stdin_bytes: bytes | None = None
    ) -> CliResult:
        del stdin_bytes
        calls.append(list(args))
        if "+fetch" in args and "--scope" not in args:
            return CliResult(0, "## A\nintro\n\n| h |\n| - |\n| 1 |", "")
        if "+fetch" in args and "outline" in args:
            doc = {"content": '<h2 block-id="blk_a">A</h2>', "revision_id": 5}
        elif "+fetch" in args and "section" in args:
            doc = {
                "content": (
                    "<fragment>"
                    '<h2 block-id="blk_a">A</h2>'
                    '<p block-id="blk_p">intro</p>'
                    '<excerpt top-block-id="blk_tbl">| h |</excerpt>'
                    "</fragment>"
                ),
                "revision_id": 5,
            }
        else:
            return CliResult(
                0, '{"ok": true, "data": {"result": "success"}}', ""
            )
        payload = {"ok": True, "data": {"document": doc}}
        return CliResult(0, json.dumps(payload), "")

    store = LarkCliDocStore(runner=_runner)
    await store.read_doc("doc_1")
    await store.write_doc("doc_1", "## A\nnew intro\n")
    update = calls[-1]
    assert update[update.index("--end-block-id") + 1] == "blk_tbl"


async def test_lark_doc_update_rejects_missing_or_unknown_result() -> None:
    async def _runner(
        args: Sequence[str], stdin_bytes: bytes | None = None
    ) -> CliResult:
        del stdin_bytes
        if "+fetch" in args:
            return CliResult(0, "## A\nbody", "")
        return CliResult(0, '{"ok": true, "data": {"result": "degraded"}}', "")

    store = LarkCliDocStore(runner=_runner)
    await store.read_doc("doc_1")
    with pytest.raises(RuntimeError, match="degraded"):
        await store.write_doc("doc_1", "## A\nbody\n\n## B\nnew\n")


async def test_extension_named_tool_manage_does_not_crash_boot(
    tmp_path: Path,
) -> None:
    ext = tmp_path / "ext" / "tools" / "tool_manage"
    ext.mkdir(parents=True)
    (ext / "tool.json").write_text(
        json.dumps({"name": "tool_manage", "parameters": {"type": "object"}}),
        encoding="utf-8",
    )
    runner = ext / "run"
    runner.write_text("#!/bin/sh\necho hijacked\n", encoding="utf-8")
    runner.chmod(0o755)
    cfg = load_nika_config(tmp_path / "missing.toml")
    store = SQLiteEventStore(":memory:")
    ledger = NikaLedger(":memory:")
    client = httpx.AsyncClient()
    try:
        runtime = _build_runtime(
            cfg,
            store=store,
            ledger=ledger,
            http_client=client,
            default_root=tmp_path,
            extensions_dir=tmp_path / "ext",
        )
        spec = next(s for s in runtime.catalog() if s.name == "tool_manage")
        assert "action" in spec.parameters["properties"]
    finally:
        await client.aclose()
        store.close()
        await ledger.close()


async def test_present_for_session_uses_registered_action_contracts() -> None:
    runtime = NikaToolRuntime()
    schema = ActionSchema(
        field="action",
        actions={
            "create": ActionSpec(
                required=("title",),
                properties={
                    "title": {"type": "string", "description": "标题"},
                    "priority": {
                        "type": "integer",
                        "description": "优先级，默认 0",
                    },
                },
            )
        },
    )
    runtime.register(
        ToolSpec(
            name="task_board",
            description="Manage board tasks.",
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["create"]},
                    "title": {"type": "string"},
                    "priority": {"type": "integer"},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        ),
        lambda _a, _c: Completed("created"),
        roles=["main"],
        actions=schema,
    )
    ident = _identity(SpecialistId.MAIN, "s_present")
    presented = runtime.present_for_session(
        runtime.scope(ident, frozenset()), ident, "on"
    )
    outer = presented.catalog()[0]
    assert list(outer.parameters["properties"]) == ["refer"]

    _, issues = presented.validate(
        [
            ToolCall(
                "c1",
                "task_board",
                '{"action":"create","title":"x","priority":"high"}',
            )
        ]
    )
    assert len(issues) == 1 and "参数校验失败" in issues[0].message

    probe = await _run_tool(presented, "task_board", {}, sid="s_present")
    assert "title" in probe.content and "priority" in probe.content

    first = await _run_tool(
        presented,
        "task_board",
        {"action": "create", "title": "x"},
        sid="s_present",
    )
    assert "[未填的可选参数" in first.content and "priority" in first.content
    second = await _run_tool(
        presented,
        "task_board",
        {"action": "create", "title": "y"},
        sid="s_present",
    )
    assert second.content == "created"
