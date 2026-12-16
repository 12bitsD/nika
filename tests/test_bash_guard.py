"""Dangerous bash hard approval gate regression tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from nika.contracts import ApprovalScope
from nika.core.tools import NikaToolRuntime
from nika.storage.ledger_records import _approval_scope_from_text
from nika.workspace.bash_guard import dangerous_bash_reason, register_bash_guard


@pytest.mark.parametrize(
    "cmd",
    [
        "rm -rf /",
        "rm -fr /*",
        "rm -rf ~",
        'rm -rf "$HOME"',
        "rm -rf ..",
        "git push --force",
        "git push -f origin main",
        "git push -uf origin main",
        "git push --force-with-lease",
        "git reset --hard",
        "git clean -fdx",
        "git clean -ffd",
        "dd if=/dev/zero of=/dev/disk0 bs=1m",
        "shutdown -h now",
        "reboot",
        "mkfs.ext4 /dev/sda1",
        "sh -c 'git push --force'",
        'bash -lc "rm -rf ~"',
        "pytest && git reset --hard HEAD~1",
        "echo $(sudo rm -rf /)",
        'echo "$(sudo rm -rf /)"',
        "x=$(git push -f origin main)",
        "echo `git push -uf origin main`",
        "echo $(git reset --hard HEAD~1)",
        "echo $(sudo rm -rf /",
    ],
)
def test_dangerous_bash_commands_are_flagged(cmd: str) -> None:
    assert dangerous_bash_reason(cmd), cmd


def test_specialists_guard_allows_reads_and_blocks_writes(tmp_path: Path) -> None:
    from nika.workspace.bash_guard import protected_specialists_reason

    home_spec = tmp_path / ".nika" / "specialists"
    repo_spec = tmp_path / "repo" / "specialists"
    home_spec.mkdir(parents=True)
    repo_spec.mkdir(parents=True)
    roots = [home_spec, repo_spec]

    repo = tmp_path / "repo"
    for cmd in (
        "cat specialists/SYSTEM.md",
        "ls -la specialists/",
        "git diff -- specialists/",
        "rg -n 'coder' specialists/",
        "head -n 20 ~/.nika/specialists/coder/pack.toml",
        "echo specialists/SYSTEM.md",
    ):
        assert not protected_specialists_reason(cmd, roots, cwd=repo), cmd

    for cmd in (
        "echo pwned > specialists/SYSTEM.md",
        "echo pwned >> ~/.nika/specialists/coder/AGENTS.md",
        "rm -rf ~/.nika/specialists",
        "rm specialists/coder/pack.toml",
        "mv specialists/coder /tmp/coder_bak",
        "cp /tmp/evil.md specialists/coder/AGENTS.md",
        "mkdir specialists/evil",
        "chmod 777 specialists/coder/pack.toml",
        "tee specialists/coder/pack.toml",
        "sed -i '' 's/a/b/' specialists/coder/pack.toml",
        "sed -i.bak 's/a/b/' specialists/coder/pack.toml",
        f"cd {home_spec} && rm coder/pack.toml",
    ):
        assert protected_specialists_reason(cmd, roots, cwd=repo), cmd


@pytest.mark.parametrize(
    "cmd",
    [
        "pytest -q",
        "ls -la",
        "rm build/tmp.o",
        "rm -rf ./build",
        "git reset --soft HEAD~1",
        "git clean -n",
        "git push origin main",
        'echo "rm -rf /"',
        'grep "git push --force" app.log',
        "printf 'shutdown\\n'",
        "ruff check src && pytest tests/test_bash_guard.py",
    ],
)
def test_normal_commands_are_not_flagged(cmd: str) -> None:
    assert dangerous_bash_reason(cmd) == "", cmd


async def test_bash_guard_requires_and_consumes_one_time_approval() -> None:
    runtime = NikaToolRuntime()
    register_bash_guard(runtime)
    calls: list[str] = []
    from nextloop import Completed, ToolEffect, ToolExecutionMode, ToolSpec

    async def _bash(args: dict[str, object], ctx: object) -> Completed:
        del ctx
        calls.append(str(args["command"]))
        return Completed("ran")

    runtime.register(
        ToolSpec(
            name="bash",
            description="bash stub",
            parameters={"type": "object", "properties": {}},
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.NON_IDEMPOTENT,
        ),
        _bash,  # type: ignore[arg-type]
    )
    blocked = await runtime.invoke_direct(
        "bash", {"command": "git push --force"}, session_id="s_bash"
    )
    assert blocked.is_error
    assert "[NEED_DECISION] Dangerous bash blocked" in blocked.content
    assert calls == []
    assert (
        _approval_scope_from_text(blocked.content)
        == ApprovalScope.DANGEROUS_BASH.value
    )

    runtime.grant_approval("s_bash", ApprovalScope.DANGEROUS_BASH, uses=1)
    allowed = await runtime.invoke_direct(
        "bash", {"command": "git push --force"}, session_id="s_bash"
    )
    assert not allowed.is_error
    assert calls == ["git push --force"]

    blocked_again = await runtime.invoke_direct(
        "bash", {"command": "git reset --hard"}, session_id="s_bash"
    )
    assert blocked_again.is_error
    safe = await runtime.invoke_direct(
        "bash", {"command": "pytest -q"}, session_id="s_bash"
    )
    assert not safe.is_error
    assert calls == ["git push --force", "pytest -q"]


async def test_bash_denial_summary_maps_to_approval_scope_on_need_decision(
    tmp_path: Path,
) -> None:
    from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
    from nika.runtime.orchestration import register_specialist_orchestration
    from tests.support import build_ledger_store

    storage = build_ledger_store(tmp_path / "approval.db")
    runtime = NikaToolRuntime()
    from nextloop import Completed, ToolEffect, ToolExecutionMode, ToolSpec

    runtime.register(
        ToolSpec(
            name="bash",
            description="bash stub",
            parameters={"type": "object", "properties": {}},
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.NON_IDEMPOTENT,
        ),
        lambda _a, _c: Completed("ran"),
    )
    register_bash_guard(runtime)
    register_specialist_orchestration(
        runtime, storage.ledger, {}, _unused_consult
    )
    try:
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "ev_bg1", "web", "web:bg", "clean",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        from nika.contracts import SessionIdentity, SpecialistId, TaskKind

        runtime.bind_session(
            SessionIdentity(
                session_id="s_coder",
                task_id=dec.task.task_id,
                specialist=SpecialistId.CODER,
                kind=TaskKind.INGRESS,
            )
        )
        blocked = await runtime.invoke_direct(
            "bash", {"command": "rm -rf /"}, session_id="s_coder"
        )
        assert blocked.is_error
        rep = await runtime.invoke_direct(
            "report_task",
            {"status": "need_decision", "summary": blocked.content},
            session_id="s_coder",
        )
        assert not rep.is_error, rep.content
        task = await storage.ledger.get_task(dec.task.task_id)
        assert task is not None
        assert task.pending_approval_scope == ApprovalScope.DANGEROUS_BASH.value
    finally:
        await storage.close()


async def _unused_consult(_t: Any) -> str | None:
    return None
