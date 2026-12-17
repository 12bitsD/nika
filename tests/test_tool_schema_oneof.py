"""Formal invariants for discriminated-union oneOf schemas and unified validation.

Covers PR-T1:
- Every registered composite tool derives a consistent ``oneOf`` union from its
  ``ActionSchema`` (branch count/required/properties match; clean sample args
  accepted at 100%; cross-action extra fields rejected at 100%).
- ``off`` / ``compact`` / ``pinned_disclosure`` share identical validation
  conclusions for complete-but-invalid arguments and missing required fields.
- Permission and validation errors use the single-line structured
  ``[TOOL_ERROR code=...] ... | hint=...`` format.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import jsonschema
from nextloop import Completed, SQLiteEventStore, ToolCall

from nika.config import (
    DeviceLinkConfig,
    WikiRepoConfig,
    WorkspaceConfig,
    load_nika_config,
)
from nika.contracts import SessionIdentity, SpecialistId, TaskKind
from nika.core.tool_actions import (
    ActionSchema,
    _allowed_action_names,
    action_schema_issues,
    missing_required_issue_message,
    tool_error,
)
from nika.core.tools import NikaToolRuntime
from nika.daemon.assembly import (
    ALL_DECLARED_TOOLS,
    _assemble_serve_tool_runtime,
)
from nika.eval.fixtures import InMemoryFeishuDocStore
from nika.memory.wiki import WikiMount, register_wiki_tool
from nika.runtime.team_ops import register_team_ops
from nika.skills.packs import load_specialist_packs
from nika.skills.skill_admin import SkillAdmin, register_skill_admin
from nika.storage.db import NikaLedger
from nika.tool_compact import CompactToolRuntime
from nika.workspace.device_link import (
    DeviceLinkRunner,
    register_device_link_tools,
    register_device_transfer_tools,
)
from nika.workspace.extensions import FilesystemExtensionEngine
from nika.workspace.workspace import WorkspaceMount, register_workspace_tools

REPO_ROOT = Path(__file__).resolve().parent.parent

REQUIRED_COMPOSITE_TOOLS = frozenset(
    {
        "wiki",
        "team_ctl",
        "session_ctl",
        "pocket",
        "shard_merge",
        "job_ctl",
        "worktree_ctl",
        "feishu_doc",
        "skill_manage",
        "tool_manage",
        "device_link",
        "watch_ctl",
        "schedule_ctl",
    }
)


@asynccontextmanager
async def _runtime_with_all_actions(
    tmp_path: Path,
) -> AsyncIterator[NikaToolRuntime]:
    cfg = load_nika_config(tmp_path / "missing.toml")
    cfg = replace(
        cfg,
        workspace=WorkspaceConfig(
            roots=(tmp_path,), scratch_root=tmp_path / "scratch"
        ),
        wikis={
            "work": WikiRepoConfig(name="work", root_path=tmp_path / "work"),
            "personal": WikiRepoConfig(
                name="personal", root_path=tmp_path / "personal"
            ),
        },
    )
    ledger = NikaLedger(tmp_path / "a.db")
    store = SQLiteEventStore(str(tmp_path / "a.db"))
    env = {
        "NIKA_POCKET_BASE_URL": "http://pocket.local",
        "NIKA_POCKET_TOKEN": "tok",
    }
    try:
        async with httpx.AsyncClient() as client:
            runtime = _assemble_serve_tool_runtime(
                cfg=cfg,
                store=store,
                ledger=ledger,
                wiki_registry=None,
                extension_engine=FilesystemExtensionEngine(tmp_path / "ext"),
                env=env,
                callback_http=client,
                lark_cli_available=False,
                feishu_doc_transport=InMemoryFeishuDocStore(),
            )
            register_team_ops(
                runtime, ledger, store, specialists=("coder", "eval", "main")
            )
            packs = load_specialist_packs(
                REPO_ROOT / "specialists",
                available_tools=ALL_DECLARED_TOOLS,
            )
            admin = SkillAdmin(
                repo_root=REPO_ROOT,
                home_dir=tmp_path / "home",
                packs=packs,
                runtime=runtime,
            )
            register_skill_admin(runtime, admin=admin)
            dl_runner = DeviceLinkRunner(
                DeviceLinkConfig(
                    hub_url="http://hub.local",
                    state_dir=tmp_path / "dl",
                )
            )
            register_device_link_tools(runtime, dl_runner)
            register_device_transfer_tools(runtime, dl_runner)
            yield runtime
    finally:
        store.close()
        await ledger.close()


def _sample_array(prop: Mapping[str, Any]) -> list[Any]:
    if int(prop.get("minItems", 0)) <= 0:
        return []
    item = prop.get("items")
    return [_sample_value(item if isinstance(item, Mapping) else {})]


def _sample_object(prop: Mapping[str, Any]) -> dict[str, Any]:
    props = prop.get("properties", {})
    required = prop.get("required", [])
    return {
        name: _sample_value(props.get(name, {}))
        for name in required
        if isinstance(name, str)
    }


def _sample_value(prop: Mapping[str, Any]) -> Any:
    if "const" in prop:
        return prop["const"]
    enum = prop.get("enum")
    if isinstance(enum, list) and enum:
        return enum[0]
    raw_type = prop.get("type")
    if isinstance(raw_type, list):
        raw_type = next((t for t in raw_type if t != "null"), "string")
    if raw_type == "boolean":
        return True
    if raw_type in ("integer", "number"):
        return prop.get("minimum", 1)
    if raw_type == "array":
        return _sample_array(prop)
    if raw_type == "object":
        return _sample_object(prop)
    return "x"


def _sample_for_branch(branch: Mapping[str, Any]) -> dict[str, Any]:
    props = branch.get("properties", {})
    required = branch.get("required", [])
    args: dict[str, Any] = {}
    for name in required:
        prop = props.get(name, {})
        if isinstance(prop, Mapping):
            args[name] = _sample_value(prop)
    # For nested union tools ensure discriminator and nested object exist.
    for name, prop in props.items():
        if isinstance(prop, Mapping) and "const" in prop:
            args[name] = prop["const"]
    return args


def _clean_action_samples(
    spec: Any, actions: ActionSchema
) -> dict[str, dict[str, Any]]:
    branches = {
        branch["properties"][actions.field]["const"]: branch
        for branch in spec.parameters.get("oneOf", [])
    }
    return {
        name: _sample_for_branch(branch) for name, branch in branches.items()
    }


def _branches_by_const(
    params: Mapping[str, Any], field: str
) -> dict[str, Mapping[str, Any]]:
    return {
        branch["properties"][field]["const"]: branch
        for branch in params["oneOf"]
    }


def _assert_nested_branch(
    name: str,
    branch: Mapping[str, Any],
    actions: ActionSchema,
    action_spec: Any,
) -> None:
    if action_spec.required:
        assert actions.nested_field in branch["required"], name
    nested = branch["properties"][actions.nested_field]
    assert nested.get("type") == "object", name
    assert nested.get("properties", {}) == dict(action_spec.properties), name
    assert list(nested.get("required", ())) == list(action_spec.required), name
    # Unknown nested params stay pass-through (documented).
    assert nested.get("additionalProperties") is not False, name
    assert nested.get("description"), name


def _assert_flat_branch(
    name: str,
    action_name: str,
    branch: Mapping[str, Any],
    action_spec: Any,
) -> None:
    bprops = branch["properties"]
    for req in action_spec.required:
        assert req in branch["required"], (name, action_name, req)
        assert req in bprops, (name, action_name, req)
    for prop_name in action_spec.properties:
        assert prop_name in bprops, (name, action_name, prop_name)


async def test_all_composite_tools_generate_consistent_oneof_schema(
    tmp_path: Path,
) -> None:
    async with _runtime_with_all_actions(tmp_path) as runtime:
        schemas = runtime.action_schemas()
        specs = {spec.name: spec for spec in runtime.catalog()}
        assert set(schemas) >= REQUIRED_COMPOSITE_TOOLS
        accepted = 0
        total_actions = 0
        polluted_rejected = 0
        total_pollutions = 0
        for name in sorted(set(schemas) | REQUIRED_COMPOSITE_TOOLS):
            spec = specs[name]
            actions = schemas[name]
            params = spec.parameters
            assert params.get("type") == "object", name
            assert isinstance(params.get("oneOf"), list), name
            allowed = _allowed_action_names(spec, actions)
            branches = _branches_by_const(params, actions.field)
            assert allowed and set(branches) == set(allowed), name
            all_props = {
                key
                for branch in branches.values()
                for key in branch.get("properties", {})
            }
            validator = jsonschema.Draft202012Validator(params)
            for action_name in allowed:
                total_actions += 1
                branch = branches[action_name]
                action_spec = actions.actions[action_name]
                assert branch.get("additionalProperties") is False
                assert actions.field in branch.get("required", ())
                bprops = branch["properties"]
                assert bprops[actions.field]["const"] == action_name
                if actions.nested_field:
                    _assert_nested_branch(name, branch, actions, action_spec)
                else:
                    _assert_flat_branch(
                        name, action_name, branch, action_spec
                    )
                sample = _sample_for_branch(branch)
                assert action_schema_issues(spec, actions, sample) == []
                assert validator.is_valid(sample), (name, action_name, sample)
                accepted += 1
                foreign = sorted(all_props - set(bprops))
                for extra in foreign:
                    total_pollutions += 1
                    bad = {**sample, extra: "x"}
                    bad_issues = action_schema_issues(spec, actions, bad)
                    assert bad_issues, (name, action_name, extra)
                    assert "TOOL_ERROR code=SCHEMA_VALIDATION" in bad_issues[0]
                    assert "不适用于" in bad_issues[0]
                    assert not validator.is_valid(bad)
                    polluted_rejected += 1
        assert total_actions > 0
        assert accepted == total_actions, "ρ_clean must be 100%"
        assert total_pollutions > 0
        assert polluted_rejected == total_pollutions


async def test_team_ctl_branch_matches_action_schema(tmp_path: Path) -> None:
    async with _runtime_with_all_actions(tmp_path) as runtime:
        spec = next(s for s in runtime.catalog() if s.name == "team_ctl")
        actions = runtime.action_schemas()["team_ctl"]
        branches = {
            branch["properties"]["action"]["const"]: branch
            for branch in spec.parameters["oneOf"]
        }
        assert set(branches) == set(actions.actions)
        for action_name, action_spec in actions.actions.items():
            branch = branches[action_name]
            assert set(branch["required"]) >= {"action", *action_spec.required}
            for prop_name in action_spec.properties:
                assert prop_name in branch["properties"]
            for prop_name in action_spec.required:
                if prop_name in action_spec.properties:
                    continue
                assert prop_name in branch["properties"]
        assert "task_id" not in actions.actions["inspect"].properties


async def test_wiki_oneof_branches_follow_mounted_repos(tmp_path: Path) -> None:
    runtime = NikaToolRuntime()
    memory = tmp_path / "memory"
    memory.mkdir()
    register_wiki_tool(
        runtime,
        WikiMount(memory_dir=memory, cache_dir=tmp_path / "cache"),
    )
    spec = next(s for s in runtime.catalog() if s.name == "wiki")
    actions = runtime.action_schemas()["wiki"]
    branches = spec.parameters["oneOf"]
    assert [b["properties"]["action"]["const"] for b in branches] == ["search"]
    assert _allowed_action_names(spec, actions) == ("search",)
    rejected = await runtime.invoke_direct(
        "wiki", {"action": "upsert", "path": "a.md", "content": "x"}
    )
    assert rejected.is_error is True
    assert "TOOL_ERROR code=SCHEMA_VALIDATION" in rejected.content
    assert "未知动作 'upsert'" in rejected.content
    assert "search" in rejected.content

    repo = tmp_path / "work"
    repo.mkdir()
    runtime_full = NikaToolRuntime()
    register_wiki_tool(
        runtime_full,
        WikiMount(work=repo, cache_dir=tmp_path / "cache2"),
    )
    full_spec = next(s for s in runtime_full.catalog() if s.name == "wiki")
    full_actions = runtime_full.action_schemas()["wiki"]
    consts = [
        b["properties"]["action"]["const"]
        for b in full_spec.parameters["oneOf"]
    ]
    assert consts == ["search", "upsert", "revert"]
    polluted = await runtime_full.invoke_direct(
        "wiki", {"action": "search", "query": "demo", "rev": "abc"}
    )
    assert polluted.is_error is True
    assert "TOOL_ERROR code=SCHEMA_VALIDATION" in polluted.content
    assert "参数 'rev' 不适用于 action='search'" in polluted.content
    missing = await runtime_full.invoke_direct(
        "wiki", {"action": "upsert", "repo": "work"}
    )
    assert missing.is_error is True
    assert "TOOL_ERROR code=MISSING_REQUIRED" in missing.content
    assert "path" in missing.content and "content" in missing.content
    assert (
        action_schema_issues(
            full_spec,
            full_actions,
            {
                "action": "search",
                "query": "demo",
                "repo": "work",
                "mode": "literal",
            },
        )
        == []
    )


async def test_pocket_oneof_scopes_params_and_allows_extra_fields(
    tmp_path: Path,
) -> None:
    async with _runtime_with_all_actions(tmp_path) as runtime:
        spec = next(s for s in runtime.catalog() if s.name == "pocket")
        actions = runtime.action_schemas()["pocket"]
        branches = {
            branch["properties"]["method"]["const"]: branch
            for branch in spec.parameters["oneOf"]
        }
        todo_set = branches["todo.set"]["properties"]["params"]
        assert set(todo_set["properties"]) == {"text", "todo_id", "done"}
        assert todo_set["required"] == ["text"]
        assert action_schema_issues(
            spec,
            actions,
            {
                "method": "todo.set",
                "params": {"text": "hi", "custom_pass_through": 1},
            },
        ) == []
        type_error = action_schema_issues(
            spec, actions, {"method": "todo.set", "params": {"text": 3}}
        )
        assert type_error
        assert "参数校验失败 (pocket.params.text)" in type_error[0]
        missing_msg = missing_required_issue_message(
            spec,
            actions,
            {"method": "event.set", "params": {"event_date": "x"}},
        )
        assert "TOOL_ERROR code=MISSING_REQUIRED" in missing_msg
        assert "start_hhmm" in missing_msg


async def test_action_validation_conclusions_match_across_modes(
    tmp_path: Path,
) -> None:
    async with _runtime_with_all_actions(tmp_path) as runtime:
        runtime.pin_role("wiki", "coder")
        names = frozenset(spec.name for spec in runtime.catalog())
        invalid_cases: list[tuple[str, dict[str, Any], str]] = [
            (
                "wiki",
                {"action": "search", "query": "demo", "rev": "abc"},
                "不适用于 action='search'",
            ),
            (
                "pocket",
                {"method": "todo.set", "params": {"text": 3}},
                "参数校验失败 (pocket.params.text)",
            ),
            (
                "session_ctl",
                {"action": "bogus"},
                "未知动作 'bogus'",
            ),
            (
                "wiki",
                {"action": "search"},
                "TOOL_ERROR code=MISSING_REQUIRED",
            ),
        ]
        messages: dict[str, dict[str, str]] = {
            f"{tool_name}:{sorted(args)}": {}
            for tool_name, args, _ in invalid_cases
        }
        for mode in ("off", "compact", "on"):
            ident = SessionIdentity(
                session_id=f"s_mode_{mode}",
                task_id=f"t_mode_{mode}",
                specialist=SpecialistId.CODER,
                kind=TaskKind.INGRESS,
            )
            scoped = runtime.scope(ident, names)
            if mode == "compact":
                presented: Any = CompactToolRuntime(
                    scoped, refine=runtime.refine_calls
                )
            else:
                presented = runtime.present_for_session(scoped, ident, mode)
            for tool_name, args, expected in invalid_cases:
                key = f"{tool_name}:{sorted(args)}"
                call = ToolCall(
                    call_id=f"c_{mode}_{key}",
                    name=tool_name,
                    arguments=json.dumps(args, ensure_ascii=False),
                )
                _, issues = presented.validate([call])
                assert len(issues) == 1, (mode, tool_name, issues)
                message = issues[0].message
                assert "[TOOL_ERROR code=" in message, message
                assert "\n" not in message, message
                assert expected in message, message
                messages[key][mode] = message
                out = await presented.execute(
                    call,
                    args,
                    session_id=ident.session_id,
                    turn=1,
                    step=1,
                    cancel=asyncio.Event(),
                )
                assert isinstance(out, Completed), (mode, tool_name, out)
                assert out.is_error is True, (mode, tool_name, out.content)
                assert out.content == message, (mode, tool_name, out.content)
        for key, per_mode in messages.items():
            assert per_mode["off"] == per_mode["compact"] == per_mode["on"], (
                key,
                per_mode,
            )


async def test_non_pinned_disclosure_missing_required_is_structured_error(
    tmp_path: Path,
) -> None:
    async with _runtime_with_all_actions(tmp_path) as runtime:
        ident = SessionIdentity(
            session_id="s_guide",
            task_id="t_guide",
            specialist=SpecialistId.CODER,
            kind=TaskKind.INGRESS,
        )
        scoped = runtime.scope(ident, frozenset({"pocket"}))
        presented = runtime.present_for_session(scoped, ident, "on")
        args = {"method": "event.set", "params": {"event_date": "2026-01-01"}}
        call = ToolCall(
            call_id="c_guide",
            name="pocket",
            arguments=json.dumps(args, ensure_ascii=False),
        )
        _, issues = presented.validate([call])
        assert len(issues) == 1
        assert "TOOL_ERROR code=MISSING_REQUIRED" in issues[0].message
        out = await presented.execute(
            call,
            args,
            session_id=ident.session_id,
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(out, Completed)
        assert out.is_error is True
        assert "TOOL_ERROR code=MISSING_REQUIRED" in out.content
        assert "start_hhmm" in out.content


async def test_structured_permission_and_validation_error_format(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    runtime = NikaToolRuntime()
    register_workspace_tools(runtime, WorkspaceMount(roots=(ws,)))

    outside = await runtime.invoke_direct(
        "grep", {"pattern": "x", "path": "/etc/passwd"}
    )
    assert outside.is_error is True
    assert outside.content.startswith(
        "[TOOL_ERROR code=PATH_OUTSIDE_ROOTS] Path outside allowed roots:"
    )
    assert f'allowed_roots=["{ws.resolve()}"]' in outside.content
    assert "hint=" in outside.content
    assert "\n" not in outside.content

    write_out = await runtime.invoke_direct(
        "write",
        {"path": str(tmp_path / "outside.txt"), "content": "x"},
    )
    assert write_out.is_error is True
    assert write_out.content.startswith(
        "[TOOL_ERROR code=PATH_OUTSIDE_ROOTS] Write target escapes allowed root:"
    )
    assert "allowed_roots=" in write_out.content
    assert "hint=" in write_out.content

    traversal = await runtime.invoke_direct(
        "write", {"path": "../escape.txt", "content": "x"}
    )
    assert traversal.is_error is True
    assert traversal.content.startswith("[TOOL_ERROR code=PATH_TRAVERSAL]")
    assert "allowed_roots=" in traversal.content
    assert "hint=" in traversal.content

    formatted = tool_error(
        "SCHEMA_VALIDATION",
        "参数校验失败 (demo.x): bad",
        fields=[("allowed_roots", '["/a"]')],
        hint="fix it",
    )
    assert formatted == (
        "[TOOL_ERROR code=SCHEMA_VALIDATION] 参数校验失败 (demo.x): bad"
        ' | allowed_roots=["/a"] | hint=fix it'
    )
    assert "\n" not in formatted
