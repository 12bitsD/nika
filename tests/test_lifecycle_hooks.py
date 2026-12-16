"""post_tool_use and turn_end lifecycle hook wiring regression tests."""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from nextloop import Completed, ToolEffect, ToolExecutionMode, ToolSpec

from nika.contracts import (
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    SessionIdentity,
    SpecialistId,
    TaskKind,
)
from nika.core.tools import NikaToolRuntime
from nika.workspace import extensions as ext_mod
from nika.workspace.extensions import FilesystemExtensionEngine
from nika.workspace.workspace import WorkspaceMount, register_workspace_tools
from tests.support import StaticModelProvider, scheduler_stack


def _write_hook(directory: Path, name: str, body: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / name
    script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    script.chmod(0o755)
    return script


def _hooked_runtime(
    tmp_path: Path, *, timeout_seconds: float = 2.0
) -> tuple[NikaToolRuntime, Path]:
    ext = tmp_path / "extensions"
    runtime = NikaToolRuntime()
    runtime.bind_session(
        SessionIdentity(
            session_id="direct",
            task_id="t_hooks",
            specialist=SpecialistId.CODER,
            kind=TaskKind.INGRESS,
        )
    )
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(tmp_path,)),
        base_env={"PATH": os.defpath},
    )
    engine = FilesystemExtensionEngine(ext, timeout_seconds=timeout_seconds)
    engine.bind_runtime(runtime)
    return runtime, ext


def _last_jsonl(path: Path) -> dict[str, Any]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return dict(json.loads(lines[-1]))


async def test_post_tool_use_appends_stdout_for_mutating_tools_only(
    tmp_path: Path,
) -> None:
    runtime, ext = _hooked_runtime(tmp_path)
    capture = tmp_path / "post_payload.jsonl"
    _write_hook(
        ext / "hooks" / "post_tool_use",
        "lint",
        f"(cat; echo) >> '{capture}'\necho 'lint: E302 expected 2 blank lines'",
    )
    target = tmp_path / "mod.py"
    w = await runtime.invoke_direct(
        "write", {"path": str(target), "content": "x = 1\n"}
    )
    assert not w.is_error
    assert w.content.endswith(
        "\n\n[post_tool_use] lint: E302 expected 2 blank lines"
    )
    payload = _last_jsonl(capture)
    assert payload["tool"] == "write"
    assert payload["arguments"]["path"] == str(target)
    assert payload["is_error"] is False
    assert payload["cwd"]

    e = await runtime.invoke_direct(
        "edit",
        {"path": str(target), "old_text": "x = 1", "new_text": "x = 2"},
    )
    assert not e.is_error and "[post_tool_use]" in e.content

    b = await runtime.invoke_direct(
        "bash", {"command": "exit 1", "cwd": str(tmp_path)}
    )
    assert b.is_error and "[post_tool_use]" in b.content
    err_payload = _last_jsonl(capture)
    assert err_payload["tool"] == "bash"
    assert err_payload["is_error"] is True

    before = len(capture.read_text(encoding="utf-8").splitlines())
    g = await runtime.invoke_direct("grep", {"pattern": "x"})
    assert not g.is_error and "[post_tool_use]" not in g.content
    assert len(capture.read_text(encoding="utf-8").splitlines()) == before


async def test_post_tool_use_chmod_toggle_timeout_and_nonzero_exit(
    tmp_path: Path,
) -> None:
    runtime, ext = _hooked_runtime(tmp_path, timeout_seconds=0.6)
    script = _write_hook(ext / "hooks" / "post_tool_use", "slow", "sleep 5")
    target = tmp_path / "mod.py"
    t0 = time.monotonic()
    w = await runtime.invoke_direct(
        "write", {"path": str(target), "content": "x = 1\n"}
    )
    assert time.monotonic() - t0 < 2.5
    assert not w.is_error and w.content == f"Wrote {target}"

    script.write_text(
        "#!/bin/sh\necho 'type error on line 3'\nexit 2\n", encoding="utf-8"
    )
    w2 = await runtime.invoke_direct(
        "write", {"path": str(target), "content": "x = 2\n"}
    )
    assert not w2.is_error
    assert w2.content.endswith("\n\n[post_tool_use] type error on line 3")

    script.chmod(0o644)
    w3 = await runtime.invoke_direct(
        "write", {"path": str(target), "content": "x = 3\n"}
    )
    assert "[post_tool_use]" not in w3.content


class _ReentrantHookSpy:
    def __init__(self, runtime: NikaToolRuntime) -> None:
        self.runtime = runtime
        self.calls = 0

    async def __call__(self, payload: Mapping[str, Any]) -> str:
        del payload
        self.calls += 1
        await self.runtime.invoke_direct(
            "write", {"path": "inner", "content": "x"}
        )
        return "hook ran"


async def test_post_tool_use_contextvar_blocks_reentrant_hooks() -> None:
    runtime = NikaToolRuntime()
    spy = _ReentrantHookSpy(runtime)
    runtime.register(
        ToolSpec(
            name="write",
            description="write stub",
            parameters={"type": "object", "properties": {}},
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.NON_IDEMPOTENT,
        ),
        lambda _a, _c: Completed("ok"),
    )
    runtime.set_post_tool_hook(spy)
    res = await runtime.invoke_direct("write", {"path": "outer"})
    assert spy.calls == 1
    assert res.content == "ok\n\n[post_tool_use] hook ran"


async def test_turn_end_hook_runs_on_scheduler_turn_settle_and_fails_open(
    tmp_path: Path,
) -> None:
    ext = tmp_path / "extensions"
    capture = tmp_path / "turn_end.jsonl"
    _write_hook(
        ext / "hooks" / "turn_end",
        "record",
        f"(cat; echo) >> '{capture}'\nexit 1",
    )
    async with scheduler_stack(
        tmp_path, provider=StaticModelProvider("turn done")
    ) as st:
        FilesystemExtensionEngine(ext).bind_runtime(st.runtime)
        task_id = await st.sched.ingest(
            IngressEnvelope(
                "evt_turn_end",
                "web",
                "web:turn_end",
                "hello",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await st.sched.drain()
        payload = await asyncio.to_thread(_last_jsonl, capture)
        assert payload["event"] == "turn_end"
        assert payload["task_id"] == task_id
        assert payload["status"] == "succeeded"


async def test_handoff_sessions_inherits_latest_hooks(tmp_path: Path) -> None:
    old_runtime, ext = _hooked_runtime(tmp_path)
    _write_hook(ext / "hooks" / "post_tool_use", "lint", "echo 'inherited'")
    new_runtime = NikaToolRuntime()
    register_workspace_tools(
        new_runtime,
        WorkspaceMount(roots=(tmp_path,)),
        base_env={"PATH": os.defpath},
    )
    new_runtime.handoff_sessions_from(old_runtime)
    target = tmp_path / "after_reload.py"
    res = await new_runtime.invoke_direct(
        "write", {"path": str(target), "content": "y = 1\n"}
    )
    assert res.content.endswith("\n\n[post_tool_use] inherited")


async def test_post_tool_and_turn_end_hooks_capped_at_five_seconds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = FilesystemExtensionEngine(tmp_path / "extensions")
    _write_hook(engine.root / "hooks" / "post_tool_use", "lint", "echo hi")
    _write_hook(engine.root / "hooks" / "turn_end", "end", "echo bye")
    budgets: list[float] = []

    async def _fake_exec(
        script: Path, payload: bytes, max_seconds: float
    ) -> tuple[int, str, str, bool]:
        del script, payload
        budgets.append(max_seconds)
        return 0, "ok", "", False

    monkeypatch.setattr(ext_mod, "_exec_hook_script", _fake_exec)
    out = await engine.run_post_tool_use({"tool": "write"})
    assert out == "ok"
    runtime = NikaToolRuntime()
    engine.bind_runtime(runtime)
    await runtime.run_turn_end_hook({"task_id": "t1"})
    assert budgets == [5.0, 5.0]


async def test_post_tool_hook_receives_workspace_cwd_and_output_summary(
    tmp_path: Path,
) -> None:
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()
    ext = tmp_path / "extensions"
    capture = tmp_path / "hook_ctx.jsonl"
    _write_hook(
        ext / "hooks" / "post_tool_use",
        "ctx",
        f"(cat; echo) >> '{capture}'",
    )
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(ws_a, ws_b)),
        base_env={"PATH": os.defpath},
    )
    FilesystemExtensionEngine(ext).bind_runtime(runtime)
    target = ws_b / "sub" / "mod.py"
    await runtime.invoke_direct(
        "write", {"path": str(target), "content": "x = 1\n"}
    )
    write_payload = await asyncio.to_thread(_last_jsonl, capture)
    assert write_payload["cwd"] == str(ws_b.resolve())
    assert write_payload["output"].startswith("Wrote ")

    cmd = f"{os.defpath and '/bin/sh'} -c 'printf \"%02050d\\n\" 0'"
    res = await runtime.invoke_direct(
        "bash", {"command": cmd, "cwd": str(ws_a)}
    )
    assert not res.is_error
    bash_payload = await asyncio.to_thread(_last_jsonl, capture)
    assert bash_payload["cwd"] == str(ws_a)
    assert len(bash_payload["output"]) == 2000


async def test_hook_runs_in_workspace_cwd_with_injected_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ext = tmp_path / "extensions"
    capture = tmp_path / "hook_cwd.txt"
    _write_hook(
        ext / "hooks" / "post_tool_use",
        "pwd_cwd",
        f"printf '%s|%s' \"$PWD\" \"$INJECTED_SAFE\" > '{capture}'",
    )
    ws = tmp_path / "repo_ws"
    ws.mkdir()
    monkeypatch.setenv("INJECTED_SAFE", "from_process_env")
    engine = FilesystemExtensionEngine(
        ext, env={"PATH": os.defpath, "INJECTED_SAFE": "from_assembly"}
    )
    await engine.run_post_tool_use(
        {
            "tool": "bash",
            "arguments": {"command": "true", "cwd": str(ws)},
            "cwd": str(ws),
            "is_error": False,
            "output": "ok",
        }
    )
    assert capture.read_text(encoding="utf-8") == f"{ws}|from_assembly"

    missing = tmp_path / "gone_ws"
    await engine.run_post_tool_use(
        {
            "tool": "bash",
            "arguments": {"command": "true", "cwd": str(missing)},
            "cwd": str(missing),
            "is_error": False,
            "output": "ok",
        }
    )
    assert capture.read_text(encoding="utf-8") == (
        f"{ext / 'hooks' / 'post_tool_use'}|from_assembly"
    )
