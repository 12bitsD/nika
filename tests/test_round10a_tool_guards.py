from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from nextloop import (
    Completed,
    EventType,
    NewEvent,
    SQLiteEventStore,
    ToolCall,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolOutcome,
    ToolSpec,
    UncertainSettled,
    with_result_reads,
)

from nika import sandbox as sandbox_module
from nika.contracts import SessionIdentity, SpecialistId, TaskKind
from nika.feishu_doc import (
    _DocEdit,
    _mutate_doc_locked,
    register_feishu_doc_tools,
)
from nika.lark_tools import CliResult, register_lark_cli_tools
from nika.sandbox import DockerEphemeralBackend, DockerPersistentBackend
from nika.testing import InMemoryFeishuDocStore
from nika.tools import NikaToolRuntime
from nika.workspace import (
    WorkspaceMount,
    _validate_bash_command,
    register_workspace_tools,
)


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


@pytest.mark.parametrize(
    "command",
    [
        "echo x#; git push",
        "echo x#; echo PWNED > AGENTS.md",
        "echo x#&& git push",
        "echo x#| git push",
        "echo x#> notes.txt; echo PWNED > AGENTS.md",
    ],
)
async def test_host_bash_guard_does_not_truncate_hash_comments(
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
    assert not (workspace / "AGENTS.md").exists()


async def test_host_bash_rejects_local_file_url_schemes(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    workspace.mkdir()
    (home / ".ssh").mkdir(parents=True)
    (home / ".nika").mkdir()
    (home / ".ssh" / "id_rsa").write_text("fake-rsa", encoding="utf-8")
    (home / ".nika" / "secrets.env").write_text(
        "FAKE_SECRET=do-not-read", encoding="utf-8"
    )
    (workspace / "notes.txt").write_text("upload", encoding="utf-8")
    runtime = _workspace_runtime(workspace, home)
    commands = [
        f"curl file://{home}/.ssh/id_rsa",
        f"curl file://{home}/.nika/secrets.env",
        f"curl -T notes.txt file://{workspace}/AGENTS.md",
        f"printf x > file://{workspace}/other.txt",
    ]

    for command in commands:
        result = await runtime.invoke_direct(
            "bash", {"command": command, "cwd": str(workspace)}
        )
        assert result.is_error, command
        assert "[BASH_BLOCKED]" in result.content, command
    assert not (workspace / "AGENTS.md").exists()


@pytest.mark.parametrize(
    "command",
    [
        "tee {AGENTS,AGENTS}.md",
        "mkdir -p {specialists,specialists}/coder && "
        "cp notes.txt {specialists,specialists}/coder/prompt.md",
        "cat {.env,.env}",
        "dd if=notes.txt of={AGENTS,AGENTS}.md",
        "truncate -s 0 {AGENTS,AGENTS}.md",
        "cp notes.txt {AGENTS,AGENTS}.md",
        "rm -f {AGENTS,AGENTS}.md",
    ],
)
async def test_host_bash_rejects_brace_expansion_before_execution(
    tmp_path: Path, command: str
) -> None:
    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    (workspace / "notes.txt").write_text("safe", encoding="utf-8")
    (workspace / ".env").write_text("FAKE_SECRET=safe", encoding="utf-8")
    (workspace / "AGENTS.md").write_text("original", encoding="utf-8")
    runtime = _workspace_runtime(workspace, home)

    result = await runtime.invoke_direct(
        "bash", {"command": command, "cwd": str(workspace)}
    )

    assert result.is_error
    assert "[BASH_BLOCKED]" in result.content


@pytest.mark.parametrize(
    "command",
    [
        "git -c core.pager=evil status",
        "git -c diff.external=evil diff",
        "git -c core.fsmonitor=evil status",
        "git -c core.hooksPath=evil status",
        "git -c filter.foo.clean=evil status",
        "git --exec-path=/tmp status",
        "git --git-dir=/tmp status",
        "git --work-tree=/tmp status",
        "git reflog delete HEAD",
        "git reflog expire --expire=now --all",
        "git reflog drop HEAD",
        "find . -delete",
        "find . -fprint out.txt",
        "find . -fprintf out.txt '%p'",
        "find . -fls out.txt",
    ],
)
def test_host_bash_blocks_unsafe_git_and_find_flags(
    tmp_path: Path, command: str
) -> None:
    error = _validate_bash_command(command, tmp_path, (tmp_path,), ())

    assert error is not None


@pytest.mark.parametrize(
    "command",
    [
        "git -c color.ui=never status",
        "git -c safe.directory=. status",
        "git reflog show",
        "find . -maxdepth 1 -print",
    ],
)
def test_host_bash_allows_safe_git_and_find_flags(
    tmp_path: Path, command: str
) -> None:
    error = _validate_bash_command(command, tmp_path, (tmp_path,), ())

    assert error is None


@pytest.mark.parametrize(
    "command",
    [
        "gawk 'BEGIN{system(\"git push\")}'",
        "tar --checkpoint-action=exec='git push' -cf out.tar notes.txt",
        "tar -I 'git push' -cf out.tar notes.txt",
        "tar --use-compress-program='git push' -cf out.tar notes.txt",
        "printf '!git push\\n' | less",
        "printf '!git push\\n' | more",
        "man git",
        "npm test",
        "sqlite3 notes.db '.output AGENTS.md'",
        "openssl rsa -in notes.txt -out out.pem",
        "rsync notes.txt /tmp/out",
    ],
)
def test_host_bash_fails_closed_on_unproven_executables(
    tmp_path: Path, command: str
) -> None:
    error = _validate_bash_command(command, tmp_path, (tmp_path,), ())

    assert error is not None
    assert "sandbox_bash" in error or "dedicated" in error


@pytest.mark.parametrize(
    "command",
    [
        "cp notes.txt denied/out",
        "mv notes.txt denied/out",
        "ln notes.txt denied/out",
        "touch denied/out",
        "mkdir denied/subdir",
        "rm -f denied/out",
    ],
)
def test_host_bash_write_destinations_use_write_containment(
    tmp_path: Path, command: str
) -> None:
    denied = tmp_path / "denied"
    denied.mkdir()

    error = _validate_bash_command(command, tmp_path, (tmp_path,), (denied,))

    assert error is not None


@pytest.mark.parametrize(
    "command",
    [
        "cp notes.txt copy.txt",
        "mv copy.txt moved.txt",
        "ln moved.txt linked.txt",
        "touch touched.txt",
        "mkdir -p subdir",
        "rm -f touched.txt",
    ],
)
def test_host_bash_allows_write_destinations_inside_workspace(
    tmp_path: Path, command: str
) -> None:
    (tmp_path / "notes.txt").write_text("safe", encoding="utf-8")

    error = _validate_bash_command(command, tmp_path, (tmp_path,), ())

    assert error is None


@pytest.mark.parametrize(
    "command",
    [
        "pytest -k 'test_foo*' tests/",
        "git log --grep='fix?'",
        "grep -rn 'TODO.*' src/",
        'pytest -k "test_bar?" tests/',
        r"grep -rn TODO\? src/",
    ],
)
def test_host_bash_allows_quoted_or_escaped_glob_patterns(
    tmp_path: Path, command: str
) -> None:
    error = _validate_bash_command(command, tmp_path, (tmp_path,), ())

    assert error is None


@pytest.mark.parametrize(
    "command",
    ["cat *.md", "git log --grep=fix?", "cat {.env,.env}"],
)
def test_host_bash_still_blocks_unquoted_globs_and_braces(
    tmp_path: Path, command: str
) -> None:
    error = _validate_bash_command(command, tmp_path, (tmp_path,), ())

    assert error is not None


async def test_consult_can_read_committed_tool_result_pages(
    tmp_path: Path,
) -> None:
    store = SQLiteEventStore(str(tmp_path / "result-pages.db"))
    try:
        epoch, seq, _ = await store.attach_writer(
            "consult-session", force=True
        )
        await store.append(
            "consult-session",
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.TOOL_RESULT,
                    1,
                    1,
                    payload={"outcome": {"content": "paged body"}},
                    event_id="evt_page",
                )
            ],
        )
        parent = NikaToolRuntime()
        inner = with_result_reads(NikaToolRuntime(), store)
        outer = parent.wrap_outermost(inner, _identity())

        specs = {spec.name: spec for spec in outer.catalog()}
        assert specs["read_tool_result"].effect == ToolEffect.READ_ONLY
        outcome = await _execute(
            outer,
            "read_tool_result",
            {"event_id": "evt_page", "offset": 0, "limit": 4096},
        )

        assert isinstance(outcome, Completed)
        assert not outcome.is_error
        assert "paged body" in outcome.content
    finally:
        store.close()


@pytest.mark.parametrize(
    "command",
    [
        "cp -t denied notes.txt",
        "mv -t denied notes.txt",
        "ln -t denied notes.txt",
        "install -t denied notes.txt",
    ],
)
def test_host_bash_rejects_write_target_directory_options(
    tmp_path: Path, command: str
) -> None:
    denied = tmp_path / "denied"
    denied.mkdir()

    error = _validate_bash_command(command, tmp_path, (tmp_path,), (denied,))

    assert error is not None


@pytest.mark.parametrize(
    "command",
    [
        "LD_PRELOAD=./evil.so cat notes.txt",
        "PATH=. git status",
        "env LD_PRELOAD=./evil.so cat notes.txt",
        "env PATH=. git status",
    ],
)
def test_host_bash_rejects_executable_environment_hijacking(
    tmp_path: Path, command: str
) -> None:
    error = _validate_bash_command(command, tmp_path, (tmp_path,), ())

    assert error is not None


@pytest.mark.parametrize(
    "command", ["LC_ALL=C git status", "TZ=UTC printf ok"]
)
def test_host_bash_allows_safe_locale_environment_assignments(
    tmp_path: Path, command: str
) -> None:
    error = _validate_bash_command(command, tmp_path, (tmp_path,), ())

    assert error is None


@pytest.mark.parametrize(
    "command",
    [
        "git reflog write refs/heads/main "
        "0123456789012345678901234567890123456789 "
        "abcdefabcdefabcdefabcdefabcdefabcdefabcd FORGED",
        "git reflog frobnicate",
        "git diff --output=denied/out",
        "git diff --ext-diff",
        "git show --textconv",
        "git branch --delete feature",
        "git tag --delete release",
        "git remote remove origin",
        "git stash drop",
        "git worktree remove /tmp/worktree",
        "git config core.pager evil",
        "git notes add -m forged HEAD",
        "git update-index --assume-unchanged notes.txt",
        "git symbolic-ref HEAD refs/heads/forged",
    ],
)
def test_git_mutation_families_fail_closed(
    tmp_path: Path, command: str
) -> None:
    denied = tmp_path / "denied"
    denied.mkdir()

    error = _validate_bash_command(command, tmp_path, (tmp_path,), (denied,))

    assert error is not None


@pytest.mark.parametrize(
    "command",
    ["git reflog show", "git reflog exists refs/heads/main", "git reflog list"],
)
def test_git_reflog_read_only_actions_are_allowed(
    tmp_path: Path, command: str
) -> None:
    error = _validate_bash_command(command, tmp_path, (tmp_path,), ())

    assert error is None


async def test_consult_dynamic_doc_read_and_unknown_tool_fallback(
    tmp_path: Path,
) -> None:
    store = SQLiteEventStore(str(tmp_path / "dynamic-consult.db"))
    doc_store = InMemoryFeishuDocStore({"doc_1": "## Intro\nread me\n"})
    parent = NikaToolRuntime()
    register_feishu_doc_tools(parent, doc_store)

    async def _filtered_handler(
        args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        del args, ctx
        return Completed("must not execute")

    parent.register(
        _tool_spec("filtered_write", ToolEffect.NON_IDEMPOTENT),
        _filtered_handler,
    )
    identity = _identity()
    scoped = parent.scope(identity, frozenset({"feishu_doc"}))
    inner = with_result_reads(scoped, store)
    outer = parent.wrap_outermost(inner, identity)

    assert "feishu_doc" in {spec.name for spec in outer.catalog()}
    read_result = await _execute(
        outer, "feishu_doc", {"action": "read", "doc_token": "doc_1"}
    )
    append_result = await _execute(
        outer,
        "feishu_doc",
        {
            "action": "append",
            "doc_token": "doc_1",
            "heading": "Forbidden",
            "content": "must not persist",
        },
    )
    filtered_result = await _execute(outer, "filtered_write", {})
    unknown_result = await _execute(outer, "missing_tool", {})

    assert isinstance(read_result, Completed)
    assert not read_result.is_error
    assert "read me" in read_result.content
    assert isinstance(append_result, Completed)
    assert append_result.is_error
    assert "read-only" in append_result.content
    assert isinstance(filtered_result, Completed)
    assert filtered_result.is_error
    assert "read-only" in filtered_result.content
    assert isinstance(unknown_result, Completed)
    assert unknown_result.is_error
    assert "missing_tool" in unknown_result.content
    store.close()


@pytest.mark.parametrize(
    "command",
    [
        "base64",
        "cal",
        "chmod",
        "chown",
        "cmp",
        "cut",
        "date",
        "dd",
        "diff",
        "env",
        "file",
        "hostname",
        "id",
        "install",
        "jobs",
        "jq",
        "md5",
        "ps",
        "seq",
        "shasum",
        "sleep",
        "stat",
        "tee",
        "tr",
        "truncate",
        "umask",
        "uname",
        "uniq",
        "which",
        "whoami",
        "yes",
    ],
)
def test_host_bash_dropped_executables_fail_at_boundary(
    tmp_path: Path, command: str
) -> None:
    error = _validate_bash_command(command, tmp_path, (tmp_path,), ())

    assert error is not None
    assert "not allowlisted" in error


@pytest.mark.parametrize(
    "command",
    ["base64 -oAGENTS.md", "base64 -i/path", "file -f/path"],
)
def test_host_bash_attached_operands_fail_at_executable_boundary(
    tmp_path: Path, command: str
) -> None:
    error = _validate_bash_command(command, tmp_path, (tmp_path,), ())

    assert error is not None
    assert "not allowlisted" in error


@pytest.mark.parametrize(
    "command",
    [
        "git grep -O'echo PWNED > AGENTS.md' -- notes",
        "git grep -O./pwn.sh -- notes",
        "git grep --open-files-in-pager='echo PWNED > AGENTS.md' -- notes",
        "git grep --open-files-in-p='git push' -- notes",
        "git grep -O'git push' -- notes",
    ],
)
async def test_host_bash_git_grep_pagers_never_execute(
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
    assert not (workspace / "AGENTS.md").exists()


@pytest.mark.parametrize(
    "command",
    [
        "head -n5 notes.txt",
        "tail -n5 notes.txt",
        "grep -f./patterns notes.txt",
        "git -C. status",
        "git log -n5",
        "find -n5",
    ],
)
def test_host_bash_attached_short_option_operands_are_rejected(
    tmp_path: Path, command: str
) -> None:
    error = _validate_bash_command(command, tmp_path, (tmp_path,), ())

    assert error is not None


@pytest.mark.parametrize(
    "command",
    [
        "head -n 5 notes.txt",
        "tail -n 5 notes.txt",
        "tail -f notes.txt",
        "grep -rn 'TODO.*' src/",
        "git -C . status --short",
        "git -P log --grep='fix?'",
        "git --no-pager log --oneline -n 1",
        "pytest -k 'test_foo*' -x -q -v -s --tb short "
        "-m smoke --maxfail 1 tests/",
    ],
)
def test_host_bash_explicit_safe_options_are_allowed(
    tmp_path: Path, command: str
) -> None:
    error = _validate_bash_command(command, tmp_path, (tmp_path,), ())

    assert error is None


@pytest.mark.parametrize(
    "command",
    [
        "pytest -p myplugin tests/",
        "pytest --basetemp=/tmp/results tests/",
        "pytest --basetemp=denied tests/",
        "pytest --result-log=results.txt tests/",
        "pytest --junitxml=results.xml tests/",
        "pytest -o cache_dir=denied tests/",
        "pytest --confcutdir=denied tests/",
        "python -m pytest --basetemp=denied tests/",
    ],
)
def test_host_bash_pytest_plugin_and_output_paths_fail_closed(
    tmp_path: Path, command: str
) -> None:
    denied = tmp_path / "denied"
    denied.mkdir()

    error = _validate_bash_command(command, tmp_path, (tmp_path,), (denied,))

    assert error is not None


@pytest.mark.parametrize(
    "command",
    ["ls --unknown", "cat --unknown", "find --unknown", "git log --unknown"],
)
def test_host_bash_unknown_flags_fail_closed(
    tmp_path: Path, command: str
) -> None:
    error = _validate_bash_command(command, tmp_path, (tmp_path,), ())

    assert error is not None


def test_host_bash_file_mutations_reject_symlink_and_source_escapes(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    denied = workspace / "denied"
    workspace.mkdir()
    outside.mkdir()
    denied.mkdir()
    (workspace / "notes.txt").write_text("safe", encoding="utf-8")
    (workspace / "link").symlink_to(outside, target_is_directory=True)
    commands = [
        "cp /etc/passwd copy.txt",
        "cp notes.txt /tmp/outside.txt",
        "cp notes.txt link/out.txt",
        "mv notes.txt ../outside.txt",
        "ln notes.txt link/out.txt",
        "mkdir link/subdir",
        "rm -rf link",
        "touch ../outside.txt",
        "rmdir denied",
    ]

    for command in commands:
        error = _validate_bash_command(
            command, workspace, (workspace,), (denied,)
        )
        assert error is not None, command


@pytest.mark.parametrize(
    "verb", ["cp notes.txt", "mv notes.txt", "ln notes.txt", "rm -f", "touch", "cat"]
)
@pytest.mark.parametrize(
    ("pattern", "protected"),
    [
        ("[A]GENTS.md", "AGENTS.md"),
        ("[s]pecialists/coder/prompt.md", "specialists/coder/prompt.md"),
        (".[g]it/config", ".git/config"),
        ("[C]LAUDE.md", "CLAUDE.md"),
        (".[e]nv", ".env"),
    ],
)
async def test_host_bash_rejects_unquoted_bracket_globs(
    tmp_path: Path, verb: str, pattern: str, protected: str
) -> None:
    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    (workspace / "specialists" / "coder").mkdir(parents=True)
    (workspace / ".git").mkdir()
    home.mkdir()
    originals = {
        "AGENTS.md": "agents original",
        "CLAUDE.md": "claude original",
        "specialists/coder/prompt.md": "specialist original",
        ".git/config": "git original",
        ".env": "FAKE_SECRET=original",
    }
    for name, content in originals.items():
        (workspace / name).write_text(content, encoding="utf-8")
    (workspace / "notes.txt").write_text("safe", encoding="utf-8")
    runtime = _workspace_runtime(workspace, home)

    result = await runtime.invoke_direct(
        "bash", {"command": f"{verb} {pattern}", "cwd": str(workspace)}
    )

    assert result.is_error
    assert "[BASH_BLOCKED]" in result.content
    assert (workspace / protected).read_text(encoding="utf-8") == originals[
        protected
    ]


@pytest.mark.parametrize(
    "command",
    [
        "grep -rn '[draft]' src/",
        r"grep -rn \[draft\] src/",
        "pytest -k '[draft]' tests/",
    ],
)
def test_host_bash_allows_quoted_and_escaped_bracket_patterns(
    tmp_path: Path, command: str
) -> None:
    error = _validate_bash_command(command, tmp_path, (tmp_path,), ())

    assert error is None


@pytest.mark.parametrize("link_kind", ["agents", "outside", "specialists"])
async def test_host_bash_cp_rejects_directory_child_symlinks(
    tmp_path: Path, link_kind: str
) -> None:
    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    (workspace / "sub").mkdir(parents=True)
    (workspace / "specialists" / "coder").mkdir(parents=True)
    home.mkdir()
    (workspace / "notes.txt").write_text("replacement", encoding="utf-8")
    (workspace / "AGENTS.md").write_text("agents original", encoding="utf-8")
    (workspace / "specialists" / "coder" / "prompt.md").write_text(
        "specialist original", encoding="utf-8"
    )
    outside = tmp_path / "outside.txt"
    outside.write_text("outside original", encoding="utf-8")
    targets = {
        "agents": "../AGENTS.md",
        "outside": str(outside),
        "specialists": "../specialists/coder/prompt.md",
    }
    (workspace / "sub" / "notes.txt").symlink_to(targets[link_kind])
    runtime = _workspace_runtime(workspace, home)

    result = await runtime.invoke_direct(
        "bash", {"command": "cp notes.txt sub", "cwd": str(workspace)}
    )

    assert result.is_error
    assert "[BASH_BLOCKED]" in result.content
    assert (workspace / "AGENTS.md").read_text(encoding="utf-8") == (
        "agents original"
    )
    assert (workspace / "specialists" / "coder" / "prompt.md").read_text(
        encoding="utf-8"
    ) == "specialist original"
    assert outside.read_text(encoding="utf-8") == "outside original"


async def test_host_bash_cp_checks_every_source_child_and_directory_source(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    (workspace / "sub").mkdir(parents=True)
    (workspace / "srcdir").mkdir()
    home.mkdir()
    (workspace / "notes.txt").write_text("first", encoding="utf-8")
    (workspace / "other.txt").write_text("second", encoding="utf-8")
    (workspace / "AGENTS.md").write_text("agents original", encoding="utf-8")
    (workspace / "sub" / "other.txt").symlink_to("../AGENTS.md")
    (workspace / "sub" / "srcdir").symlink_to("../AGENTS.md")
    runtime = _workspace_runtime(workspace, home)

    multiple = await runtime.invoke_direct(
        "bash", {"command": "cp notes.txt other.txt sub", "cwd": str(workspace)}
    )
    recursive = await runtime.invoke_direct(
        "bash", {"command": "cp -r srcdir sub", "cwd": str(workspace)}
    )

    assert multiple.is_error
    assert "[BASH_BLOCKED]" in multiple.content
    assert recursive.is_error
    assert "[BASH_BLOCKED]" in recursive.content
    assert (workspace / "AGENTS.md").read_text(encoding="utf-8") == (
        "agents original"
    )


@pytest.mark.parametrize(
    "command",
    [
        "find . -name notes -o -name other",
        "find . -name notes -or -name other",
        "find . -name notes -a -name other",
        "find . -name notes -and -name other",
        "git ls-files --exclude-standard",
        "true",
        "false",
        "ls --color",
        "ls --color=auto",
        "grep --color TODO notes.txt",
        "grep --color=auto TODO notes.txt",
    ],
)
def test_host_bash_round4_option_schema_controls(
    tmp_path: Path, command: str
) -> None:
    error = _validate_bash_command(command, tmp_path, (tmp_path,), ())

    assert error is None


def _process_group_members(pgid: int) -> list[tuple[int, str]]:
    output = subprocess.check_output(
        ["ps", "-eo", "pid,pgid,args"], text=True
    )
    members: list[tuple[int, str]] = []
    for line in output.splitlines()[1:]:
        parts = line.split(None, 2)
        if len(parts) != 3 or not parts[0].isdigit():
            continue
        if int(parts[1]) == pgid:
            members.append((int(parts[0]), parts[2]))
    return members


async def test_dash_cleanup_kills_entire_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "leader.pid"
    leader_script = f"printf '%s' \"$$\" > {pid_file}; sleep 60 & sleep 60"
    leader = await asyncio.to_thread(
        subprocess.Popen,
        ["/bin/dash", "-lc", leader_script],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        preexec_fn=os.setsid,
    )
    try:
        for _ in range(100):
            member_count = len(_process_group_members(leader.pid))
            has_leader_and_sleeps = pid_file.exists() and member_count >= 2
            if has_leader_and_sleeps:
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("session leader and two sleeps did not start")
        commands: list[list[str]] = []

        async def _fake_run(
            argv: Sequence[str], **_kwargs: Any
        ) -> sandbox_module.ExecResult:
            commands.append(list(argv))
            return sandbox_module.ExecResult("", "", 0)

        monkeypatch.setattr(sandbox_module, "_run_subproc", _fake_run)
        backend = DockerPersistentBackend(
            profile_name="dash-check",
            image="image:test",
            mounts=(),
            home_root=tmp_path,
        )
        await backend._terminate_exec(str(pid_file))
        cleanup_script = commands[0][-1]
        completed = await asyncio.to_thread(
            subprocess.run,
            ["/bin/dash", "-lc", cleanup_script],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        await asyncio.sleep(0.05)
        survivors = [
            (pid, command)
            for pid, command in _process_group_members(leader.pid)
            if "sleep 60" in command
        ]
        assert survivors == []
    finally:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(leader.pid, signal.SIGKILL)
        await asyncio.to_thread(leader.wait, timeout=2)


def _docker_available_for_round5() -> bool:
    try:
        result = subprocess.run(
            ["docker", "info"], capture_output=True, timeout=5, check=False
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _docker_sleep_survivors(container_name: str) -> list[str]:
    script = (
        "for p in /proc/[0-9]*; do "
        'if [ -r "$p/stat" ] && [ -r "$p/comm" ]; then '
        'read -r pid name state rest < "$p/stat"; '
        'comm=$(cat "$p/comm"); '
        'cmd=$(tr \'\\000\' \' \' < "$p/cmdline"); '
        'if [ "$comm" = "sleep" ] && [ "$state" != "Z" ]; then '
        'case "$cmd" in *"sleep 60"*) '
        'printf \'%s %s %s\\n\' "${p##*/}" "$state" "$cmd";; esac; '
        "fi; fi; done"
    )
    result = subprocess.run(
        ["docker", "exec", container_name, "/bin/sh", "-lc", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


@pytest.mark.parametrize(
    "interruption", ["timeout", "cancel_event", "cancelled_error"]
)
async def test_real_docker_timeout_and_cancellation_leave_no_sleep_processes(
    interruption: str,
) -> None:
    if not _docker_available_for_round5():
        if os.environ.get("NIKA_REQUIRE_DOCKER") == "1":
            pytest.fail("Docker required by NIKA_REQUIRE_DOCKER=1")
        pytest.skip("Docker unavailable")
    backend = DockerPersistentBackend(
        profile_name=f"r5-{interruption}",
        image="python:3.11-slim-bookworm",
        mounts=(),
        home_root=Path.home(),
    )
    try:
        if interruption == "timeout":
            result = await backend.execute(
                "sleep 60 & sleep 60", max_seconds=0.5
            )
            assert result.timed_out
        elif interruption == "cancel_event":
            cancel = asyncio.Event()
            task = asyncio.create_task(
                backend.execute(
                    "sleep 60 & sleep 60", max_seconds=30, cancel=cancel
                )
            )
            await asyncio.sleep(0.5)
            cancel.set()
            result = await task
            assert result.cancelled
        else:
            task = asyncio.create_task(
                backend.execute("sleep 60 & sleep 60", max_seconds=30)
            )
            await asyncio.sleep(0.5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        await asyncio.sleep(0.1)
        assert _docker_sleep_survivors(backend.container_name) == []
    finally:
        await backend.close()
