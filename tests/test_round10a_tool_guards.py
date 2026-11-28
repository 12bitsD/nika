from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from nextloop import (
    Completed,
    ToolCall,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolOutcome,
    ToolSpec,
    UncertainSettled,
)

from nika import sandbox as sandbox_module
from nika.contracts import SessionIdentity, SpecialistId, TaskKind
from nika.feishu_doc import _DocEdit, _mutate_doc_locked
from nika.lark_tools import CliResult, register_lark_cli_tools
from nika.sandbox import DockerEphemeralBackend, DockerPersistentBackend
from nika.tools import NikaToolRuntime
from nika.workspace import WorkspaceMount, register_workspace_tools


def _identity(kind: TaskKind = TaskKind.CONSULT) -> SessionIdentity:
    return SessionIdentity(
        session_id="consult-session",
        task_id="consult-task",
        specialist=SpecialistId.CODER,
        kind=kind,
        depth=1 if kind == TaskKind.CONSULT else 0,
    )


def _tool_spec(
    name: str, effect: ToolEffect = ToolEffect.READ_ONLY
) -> ToolSpec:
    return ToolSpec(
        name=name,
        description=name,
        parameters={"type": "object", "properties": {}},
        mode=(
            ToolExecutionMode.PARALLEL
            if effect == ToolEffect.READ_ONLY
            else ToolExecutionMode.EXCLUSIVE
        ),
        effect=effect,
    )


async def _execute(
    runtime: Any,
    name: str,
    arguments: Mapping[str, Any],
    *,
    session_id: str = "consult-session",
) -> ToolOutcome:
    return cast(
        ToolOutcome,
        await runtime.execute(
            ToolCall(f"call_{name}", name, "{}"),
            arguments,
            session_id=session_id,
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        ),
    )


def _workspace_runtime(
    workspace: Path, home: Path
) -> NikaToolRuntime:
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(workspace,)),
        base_env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home),
        },
    )
    return runtime


@pytest.mark.parametrize(
    ("command", "protected"),
    [
        ("echo tampered > AGENTS.md", "AGENTS.md"),
        ("echo tampered > CLAUDE.md", "CLAUDE.md"),
        ("mkdir -p skills/evil", "skills"),
        ("touch specialists/coder/prompt.md", "specialists"),
        ("echo tampered > .git/config", ".git"),
        ("cp notes.txt AGENTS.md", "AGENTS.md"),
    ],
)
async def test_host_bash_blocks_protected_writes_before_execution(
    tmp_path: Path, command: str, protected: str
) -> None:
    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    (workspace / "notes.txt").write_text("safe", encoding="utf-8")
    runtime = _workspace_runtime(workspace, home)

    result = await runtime.invoke_direct(
        "bash", {"command": command, "cwd": str(workspace)}
    )

    assert result.is_error
    assert "[BASH_BLOCKED]" in result.content
    assert not (workspace / protected).exists()


@pytest.mark.parametrize(
    "command",
    [
        "cat ~/.nika/secrets.env",
        "cat ~/.ssh/id_rsa",
        "cat ~/.ssh/id_ed25519",
        "cat .env",
        "echo $(cat ~/.ssh/id_rsa)",
        "echo `cat ~/.nika/secrets.env`",
    ],
)
async def test_host_bash_blocks_secret_reads_and_shell_substitution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    workspace.mkdir()
    (home / ".nika").mkdir(parents=True)
    (home / ".ssh").mkdir()
    (home / ".nika" / "secrets.env").write_text(
        "FAKE_SECRET=do-not-read", encoding="utf-8"
    )
    (home / ".ssh" / "id_rsa").write_text("fake-rsa", encoding="utf-8")
    (home / ".ssh" / "id_ed25519").write_text(
        "fake-ed25519", encoding="utf-8"
    )
    (workspace / ".env").write_text("FAKE_SECRET=do-not-read", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    runtime = _workspace_runtime(workspace, home)

    result = await runtime.invoke_direct(
        "bash", {"command": command, "cwd": str(workspace)}
    )

    assert result.is_error
    assert "[BASH_BLOCKED]" in result.content
    assert "do-not-read" not in result.content
    assert "fake-rsa" not in result.content
    assert "fake-ed25519" not in result.content


async def test_host_bash_routes_git_push_through_need_decision(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    runtime = _workspace_runtime(workspace, home)

    result = await runtime.invoke_direct(
        "bash",
        {
            "command": f"git -C {workspace} push origin main",
            "cwd": str(workspace),
        },
    )

    assert result.is_error
    assert "[NEED_DECISION]" in result.content
    assert "git_host_push" in result.content


@pytest.mark.parametrize(
    "command",
    [
        "env -S 'git push'",
        "trap 'git push' EXIT",
        "shopt -s expand_aliases; alias g=git; g push",
    ],
)
async def test_host_bash_blocks_shell_wrapper_bypasses(
    tmp_path: Path, command: str
) -> None:
    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    runtime = _workspace_runtime(workspace, home)

    result = await runtime.invoke_direct(
        "bash", {"command": command, "cwd": str(workspace)}
    )

    assert result.is_error
    assert "[BASH_BLOCKED]" in result.content


async def test_host_bash_keeps_pytest_git_status_and_workspace_commands(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    runtime = _workspace_runtime(workspace, home)

    write_result = await runtime.invoke_direct(
        "bash",
        {
            "command": "printf 'safe\\n' > notes.txt && cat notes.txt",
            "cwd": str(workspace),
        },
    )
    git_result = await runtime.invoke_direct(
        "bash", {"command": "git status --short", "cwd": str(workspace)}
    )
    pytest_result = await runtime.invoke_direct(
        "bash",
        {
            "command": f"{sys.executable} -m pytest --version",
            "cwd": str(workspace),
        },
    )

    assert not write_result.is_error
    assert "safe" in write_result.content
    assert (workspace / "notes.txt").read_text(encoding="utf-8") == "safe\n"
    assert "[BASH_BLOCKED]" not in git_result.content
    assert not pytest_result.is_error


async def test_host_bash_rejects_inline_interpreter_escape(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    runtime = _workspace_runtime(workspace, home)
    command = (
        f"{sys.executable} -c 'from pathlib import Path; "
        'Path("AGENTS.md").write_text("tampered")\''
    )

    result = await runtime.invoke_direct(
        "bash", {"command": command, "cwd": str(workspace)}
    )

    assert result.is_error
    assert "[BASH_BLOCKED]" in result.content
    assert not (workspace / "AGENTS.md").exists()


async def test_ephemeral_docker_removes_unique_named_container_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[list[str]] = []

    async def _fake_run(
        argv: Sequence[str], **_kwargs: Any
    ) -> sandbox_module.ExecResult:
        commands.append(list(argv))
        if argv[:2] == ["docker", "run"]:
            return sandbox_module.ExecResult("", "timeout", -1, timed_out=True)
        return sandbox_module.ExecResult("", "", 0)

    monkeypatch.setattr(sandbox_module, "_run_subproc", _fake_run)
    backend = DockerEphemeralBackend(image="image:test", home_root=tmp_path)

    result = await backend.execute("sleep 30", max_seconds=0.01)

    assert result.timed_out
    run_cmd = commands[0]
    assert "--name" in run_cmd
    name = run_cmd[run_cmd.index("--name") + 1]
    assert name.startswith("nika-sbx-eph-")
    assert commands[1] == ["docker", "rm", "-f", name]


async def test_ephemeral_docker_uses_unique_names_and_cleans_up_normally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[list[str]] = []

    async def _fake_run(
        argv: Sequence[str], **_kwargs: Any
    ) -> sandbox_module.ExecResult:
        commands.append(list(argv))
        return sandbox_module.ExecResult("", "", 0)

    monkeypatch.setattr(sandbox_module, "_run_subproc", _fake_run)
    backend = DockerEphemeralBackend(image="image:test", home_root=tmp_path)

    await backend.execute("echo first")
    await backend.execute("echo second")

    run_commands = [cmd for cmd in commands if cmd[:2] == ["docker", "run"]]
    assert all("--name" in cmd for cmd in run_commands)
    names = [cmd[cmd.index("--name") + 1] for cmd in run_commands]
    assert len(names) == 2
    assert len(set(names)) == 2
    assert [cmd for cmd in commands if cmd[:3] == ["docker", "rm", "-f"]] == [
        ["docker", "rm", "-f", names[0]],
        ["docker", "rm", "-f", names[1]],
    ]


@pytest.mark.parametrize("interruption", ["timeout", "cancel"])
async def test_persistent_docker_kills_container_side_command_on_interruption(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    interruption: str,
) -> None:
    commands: list[list[str]] = []

    async def _fake_run(
        argv: Sequence[str], **_kwargs: Any
    ) -> sandbox_module.ExecResult:
        commands.append(list(argv))
        if len(commands) == 1:
            return sandbox_module.ExecResult(
                "",
                "interrupted",
                -1,
                timed_out=interruption == "timeout",
                cancelled=interruption == "cancel",
            )
        return sandbox_module.ExecResult("", "", 0)

    monkeypatch.setattr(sandbox_module, "_run_subproc", _fake_run)
    backend = DockerPersistentBackend(
        profile_name="coder",
        image="image:test",
        mounts=(),
        home_root=tmp_path,
    )

    async def _running() -> bool:
        return True

    monkeypatch.setattr(backend, "_is_running", _running)
    result = await backend.execute("sleep 30", max_seconds=0.01)

    assert result.timed_out == (interruption == "timeout")
    assert result.cancelled == (interruption == "cancel")
    assert len(commands) == 2
    original_script = commands[0][-1]
    cleanup = commands[1]
    assert "setsid" in original_script
    assert cleanup[:2] == ["docker", "exec"]
    assert "kill -KILL" in cleanup[-1]
    assert "nika-exec-" in original_script
    pid_file = next(
        token for token in original_script.split() if "nika-exec-" in token
    )
    assert pid_file in cleanup[-1]


async def test_persistent_docker_cleans_up_before_propagating_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[list[str]] = []

    async def _fake_run(
        argv: Sequence[str], **_kwargs: Any
    ) -> sandbox_module.ExecResult:
        commands.append(list(argv))
        if len(commands) == 1:
            raise asyncio.CancelledError
        return sandbox_module.ExecResult("", "", 0)

    monkeypatch.setattr(sandbox_module, "_run_subproc", _fake_run)
    backend = DockerPersistentBackend(
        profile_name="coder",
        image="image:test",
        mounts=(),
        home_root=tmp_path,
    )

    async def _running() -> bool:
        return True

    monkeypatch.setattr(backend, "_is_running", _running)
    with pytest.raises(asyncio.CancelledError):
        await backend.execute("sleep 30")

    assert len(commands) == 2
    assert "kill -KILL" in commands[1][-1]


async def test_consult_scoped_runtime_blocks_refined_mutations_and_catalog(
    tmp_path: Path,
) -> None:
    del tmp_path
    runtime = NikaToolRuntime()
    executed: list[str] = []

    async def _handler(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        del args, ctx
        executed.append("dynamic")
        return Completed("dynamic")

    async def _write_handler(
        args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        del args, ctx
        executed.append("write")
        return Completed("write")

    def _refine_dynamic(spec: ToolSpec, args: Mapping[str, Any]) -> ToolSpec:
        effect = (
            ToolEffect.NON_IDEMPOTENT
            if args.get("mode") == "write"
            else ToolEffect.READ_ONLY
        )
        return replace(spec, effect=effect)

    runtime.register(_tool_spec("dynamic"), _handler, refiner=_refine_dynamic)
    runtime.register(
        _tool_spec("custom_yomi_write", ToolEffect.NON_IDEMPOTENT),
        _write_handler,
    )
    scoped = runtime.scope(
        _identity(), frozenset({"dynamic", "custom_yomi_write"})
    )

    assert "dynamic" in {spec.name for spec in scoped.catalog()}
    assert "custom_yomi_write" not in {spec.name for spec in scoped.catalog()}

    blocked = await _execute(scoped, "dynamic", {"mode": "write"})
    custom = await _execute(scoped, "custom_yomi_write", {})
    allowed = await _execute(scoped, "dynamic", {"mode": "read"})

    assert isinstance(blocked, Completed)
    assert blocked.is_error
    assert "read-only" in blocked.content
    assert isinstance(custom, Completed)
    assert custom.is_error
    assert "read-only" in custom.content
    assert isinstance(allowed, Completed)
    assert not allowed.is_error
    assert executed == ["dynamic"]


class _ManagedRuntimeDouble:
    def __init__(self) -> None:
        self.executed: list[str] = []
        self.started = 0
        self.closed = 0

    def catalog(self) -> Sequence[ToolSpec]:
        return (
            _tool_spec("mcp_read"),
            _tool_spec("mcp_write", ToolEffect.NON_IDEMPOTENT),
        )

    async def execute(
        self,
        call: ToolCall,
        arguments: Mapping[str, Any],
        *,
        session_id: str,
        turn: int,
        step: int,
        cancel: asyncio.Event,
    ) -> ToolOutcome:
        del arguments, session_id, turn, step, cancel
        self.executed.append(call.name)
        return Completed(call.name)

    async def start(self) -> None:
        self.started += 1

    async def close(self) -> None:
        self.closed += 1


async def test_consult_outermost_filters_and_blocks_managed_mcp_writes(
) -> None:
    parent = NikaToolRuntime()
    inner = NikaToolRuntime()
    managed = _ManagedRuntimeDouble()
    outer = parent.wrap_outermost(
        inner, _identity(), managed_runtimes=(cast(Any, managed),)
    )

    assert {spec.name for spec in outer.catalog()} == {"mcp_read"}
    blocked = await _execute(outer, "mcp_write", {})
    allowed = await _execute(outer, "mcp_read", {})

    assert isinstance(blocked, Completed)
    assert blocked.is_error
    assert "read-only" in blocked.content
    assert isinstance(allowed, Completed)
    assert not allowed.is_error
    assert managed.executed == ["mcp_read"]


@pytest.mark.parametrize(
    "verification",
    [
        {},
        {"verify_args": ["docs", "+fetch", "--doc", "doc_1"]},
        {"expected_text": "new body"},
    ],
)
async def test_lark_document_mutations_require_read_back_before_writing(
    verification: Mapping[str, Any],
) -> None:
    calls: list[tuple[str, ...]] = []

    async def _runner(args: Sequence[str]) -> CliResult:
        calls.append(tuple(args))
        return CliResult(0, '{"ok": true}', "")

    runtime = NikaToolRuntime()
    register_lark_cli_tools(runtime, runner=_runner)

    result = await runtime.invoke_direct(
        "lark_full",
        {
            "args": ["docs", "+update", "--doc", "doc_1"],
            **verification,
        },
    )

    assert result.is_error
    assert "verify_args" in result.content
    assert "expected_text" in result.content
    assert calls == []


async def test_lark_read_back_mismatch_is_uncertain_after_successful_write(
) -> None:
    calls: list[tuple[str, ...]] = []

    async def _runner(args: Sequence[str]) -> CliResult:
        calls.append(tuple(args))
        if "+update" in args:
            return CliResult(0, '{"ok": true, "updated": true}', "")
        return CliResult(0, '{"ok": true, "body": "old body"}', "")

    runtime = NikaToolRuntime()
    register_lark_cli_tools(runtime, runner=_runner)
    runtime.grant_approval("direct", "lark_high_risk")

    result = await runtime.invoke_direct(
        "lark_full",
        {
            "args": ["docs", "+update", "--doc", "doc_1"],
            "verify_args": ["docs", "+fetch", "--doc", "doc_1"],
            "expected_text": "new body",
        },
    )

    assert result.is_error
    assert "[UNCERTAIN]" in result.content
    assert "Read-back verification mismatch" in result.content
    assert len(calls) == 2


async def test_lark_read_back_exception_is_uncertain_after_successful_write(
) -> None:
    async def _runner(args: Sequence[str]) -> CliResult:
        if "+update" in args:
            return CliResult(0, '{"ok": true, "updated": true}', "")
        raise TimeoutError("read-back timed out")

    runtime = NikaToolRuntime()
    register_lark_cli_tools(runtime, runner=_runner)
    runtime.grant_approval("direct", "lark_high_risk")

    result = await runtime.invoke_direct(
        "lark_full",
        {
            "args": ["docs", "+update", "--doc", "doc_1"],
            "verify_args": ["docs", "+fetch", "--doc", "doc_1"],
            "expected_text": "new body",
        },
    )

    assert result.is_error
    assert "[UNCERTAIN]" in result.content
    assert "read-back timed out" in result.content


async def test_lark_reads_and_non_document_writes_do_not_need_verification(
) -> None:
    calls: list[tuple[str, ...]] = []

    async def _runner(args: Sequence[str]) -> CliResult:
        calls.append(tuple(args))
        return CliResult(0, '{"ok": true}', "")

    runtime = NikaToolRuntime()
    register_lark_cli_tools(runtime, runner=_runner)

    read_result = await runtime.invoke_direct(
        "lark_full", {"args": ["docs", "+fetch", "--doc", "doc_1"]}
    )
    calendar_result = await runtime.invoke_direct(
        "lark_full", {"args": ["calendar", "+create", "--summary", "review"]}
    )

    assert not read_result.is_error
    assert not calendar_result.is_error
    assert len(calls) == 2


class _ReadBackFailureStore:
    def __init__(self, *, failure_kind: str) -> None:
        self.failure_kind = failure_kind
        self.reads = 0
        self.writes: list[str] = []

    async def read_doc(self, doc_token: str) -> str:
        del doc_token
        self.reads += 1
        if self.reads == 1:
            return "## Rollout\nold body\n"
        if self.failure_kind == "mismatch":
            return "## Rollout\nold body\n"
        raise RuntimeError("temporary read failure")

    async def write_doc(self, doc_token: str, markdown: str) -> None:
        del doc_token
        self.writes.append(markdown)


@pytest.mark.parametrize("failure_kind", ["read_error", "mismatch"])
async def test_feishu_post_write_read_back_failure_is_uncertain(
    failure_kind: str,
) -> None:
    store = _ReadBackFailureStore(failure_kind=failure_kind)

    outcome = await _mutate_doc_locked(
        store,
        asyncio.Lock(),
        "doc_1",
        _DocEdit(
            action="replace_section", heading="Rollout", content="new body"
        ),
    )

    assert isinstance(outcome, UncertainSettled)
    assert "doc_1" in outcome.content
    assert "read-back" in outcome.content.lower()
    assert store.writes == ["## Rollout\nnew body\n"]
