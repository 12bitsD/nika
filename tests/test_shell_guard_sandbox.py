"""Shell Guard Sandbox regression scenarios consolidated from Rounds 1-10."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from nextloop import (
    CandidateRequest,
    Completed,
    EventType,
    FinishReason,
    HarnessError,
    LoopConfig,
    ModelResponse,
    NewEvent,
    SQLiteEventStore,
    ToolCall,
    ToolConfig,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolOutcome,
    ToolSpec,
    TurnStatus,
    UncertainSettled,
    new_id,
    with_result_reads,
)
from support import REPO_ROOT, InMemoryFeishuDocStore

from nika import extensions as extensions_module
from nika import lark_tools as lark_tools_module
from nika import packs as packs_module
from nika import sandbox as sandbox_module
from nika import workspace as workspace_module
from nika.auth import SingleUserAuth
from nika.cli import run_cli
from nika.config import SandboxConfig, SandboxProfileConfig, load_nika_config
from nika.contracts import (
    ControlAction,
    ControlActionKind,
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    ReportStatus,
    SessionIdentity,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.daemon.assembly import ALL_DECLARED_TOOLS
from nika.db import NikaLedger
from nika.extensions import YomiExtensionEngine
from nika.feishu import RecordedFeishuTransport
from nika.feishu_doc import (
    _DocEdit,
    _mutate_doc_locked,
    register_feishu_doc_tools,
)
from nika.lark_tools import CliResult, register_lark_cli_tools
from nika.mcp_bridge import build_nextloop_mcp_configs
from nika.memory_prefix import FrozenPrefixAssembler
from nika.packs import SpecialistPack, load_specialist_packs
from nika.proc import run_bounded_process
from nika.sandbox import (
    BindMountSpec,
    DockerEphemeralBackend,
    DockerPersistentBackend,
    SandboxManager,
    register_sandbox_tools,
    validate_bind_mounts,
)
from nika.scheduler import ORCHESTRATION_TOOLS, NikaScheduler, SchedulerDeps
from nika.sessions import register_session_tools
from nika.shell_guard import validate_host_bash
from nika.tools import NikaToolRuntime, OutermostToolRuntime
from nika.workspace import (
    WorkspaceMount,
    register_workspace_tools,
    resolve_read_path,
    resolve_write_path,
)


def _validate_bash_command(
    command: str,
    cwd: Path,
    roots: Sequence[Path],
    denied_roots: Sequence[Path],
) -> str | None:
    return validate_host_bash(
        command,
        cwd=cwd,
        resolve_read_target=lambda target: resolve_read_path(target, roots),
        resolve_write_target=lambda target: resolve_write_path(
            target, roots, denied_roots
        ),
    )


async def _m2_read_background_pid(pid_file: Path) -> int:
    for _ in range(200):
        try:
            raw_pid = await asyncio.to_thread(
                pid_file.read_text, encoding="utf-8"
            )
            return int(raw_pid.strip())
        except (FileNotFoundError, ValueError):
            await asyncio.sleep(0.01)
    raise AssertionError(f"Background child PID was not written: {pid_file}")


async def _m2_assert_process_died(pid: int) -> None:
    for _ in range(200):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"Background child process is still alive: {pid}")


class _m2_PrefixCapturingProvider:
    def __init__(self) -> None:
        self.system_hashes: list[str] = []
        self.system_texts: list[str] = []
        self.user_texts: list[str] = []

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_txt = "\n".join(
            m.content for m in request.messages if m.role == "system"
        )
        usr_txt = request.messages[-1].content or ""
        self.system_texts.append(sys_txt)
        self.system_hashes.append(
            hashlib.sha256(sys_txt.encode("utf-8")).hexdigest()
        )
        self.user_texts.append(usr_txt)
        return ModelResponse(content="DONE", finish_reason=FinishReason.STOP)


class _m2_ApprovalFlowProvider:
    def __init__(self, gate: asyncio.Event | None = None) -> None:
        self.calls = 0
        self.requests: list[CandidateRequest] = []
        self.started = asyncio.Event()
        self._gate = gate

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        self.calls += 1
        self.requests.append(request)
        if self.calls == 1:
            self.started.set()
            if self._gate is not None:
                await self._gate.wait()
        if self.calls <= 2:
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        call_id=f"call_lark_approval_{self.calls}",
                        name="lark_full",
                        arguments=json.dumps(
                            {"args": ["drive", "delete", "file_1"]}
                        ),
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        return ModelResponse(
            content="approved write completed", finish_reason=FinishReason.STOP
        )


_UNSAFE_RAW_API_CASES = (
    ("api", "--json", "PATCH", "/open-apis/docx/v1/documents/x"),
    ("api", "-v", "POST", "/open-apis/docx/v1/documents"),
    ("api",),
    ("api", "--unknown", "GET", "/open-apis/bot/v3/info"),
    ("api", "GET", "/open-apis/im/v1/files/x/download", "--output", "/tmp/pwn"),
    (
        "api",
        "GET",
        "/open-apis/bot/v3/info",
        "--file",
        "/Users/user/.nika/secrets.env",
    ),
    ("api", "GET", "/open-apis/bot/v3/info", "--data", "{}"),
    ("api", "GET", "/open-apis/bot/v3/info", "--unknown"),
    ("api", "GET", "/open-apis/bot/v3/info", "extra_positional"),
)


async def test_lark_cli_permission_split_auth_expiry_and_readback() -> None:
    calls: list[tuple[str, ...]] = []
    doc_body = {"value": "initial"}

    async def _fake_runner(args: Sequence[str]) -> CliResult:
        calls.append(tuple(args))
        joined = " ".join(args)
        if "expired_probe" in joined:
            return CliResult(
                returncode=3,
                stdout=json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "type": "authentication",
                            "subtype": "token_missing",
                            "message": "need_user_authorization",
                            "hint": "run `lark-cli auth login --recommend`",
                        },
                    }
                ),
                stderr="",
            )
        if "patch_noop" in joined:
            return CliResult(returncode=0, stdout='{"ok": true}', stderr="")
        if "patch_ok" in joined:
            doc_body["value"] = "updated anchor text"
            return CliResult(returncode=0, stdout='{"ok": true}', stderr="")
        if "read_doc" in joined:
            return CliResult(
                returncode=0,
                stdout=json.dumps(
                    {"ok": True, "data": {"body": doc_body["value"]}}
                ),
                stderr="",
            )
        return CliResult(
            returncode=0,
            stdout=json.dumps({"ok": True, "data": {"items": []}}),
            stderr="",
        )

    runtime = NikaToolRuntime()
    register_lark_cli_tools(runtime, runner=_fake_runner)
    ok_read = await runtime.invoke_direct(
        "lark_read", {"args": ["im", "+chat-list"]}
    )
    assert not ok_read.is_error
    bad_write = await runtime.invoke_direct(
        "lark_read", {"args": ["docs", "delete", "doc_1"]}
    )
    assert bad_write.is_error and "rejects mutating" in bad_write.content
    blocked = await runtime.invoke_direct(
        "lark_full", {"args": ["drive", "delete", "file_1"]}
    )
    assert blocked.is_error and "[NEED_DECISION]" in blocked.content
    forged = await runtime.invoke_direct(
        "lark_full", {"args": ["drive", "delete", "file_1"], "approved": True}
    )
    assert forged.is_error and "approved" in forged.content
    runtime.grant_approval("direct", "lark_high_risk")
    allowed = await runtime.invoke_direct(
        "lark_full", {"args": ["drive", "delete", "file_1"]}
    )
    assert not allowed.is_error
    blocked_again = await runtime.invoke_direct(
        "lark_full", {"args": ["drive", "delete", "file_1"]}
    )
    assert blocked_again.is_error and "[NEED_DECISION]" in blocked_again.content
    exp = await runtime.invoke_direct(
        "lark_read", {"args": ["docs", "get", "expired_probe"]}
    )
    assert exp.is_error and "LARK_AUTH_REQUIRED" in exp.content
    assert "lark-cli auth login" in exp.content
    drop = await runtime.invoke_direct(
        "lark_full",
        {
            "args": ["docs", "patch_noop"],
            "verify_args": ["docs", "read_doc"],
            "expected_text": "updated anchor text",
        },
    )
    assert drop.is_error and "Read-back verification mismatch" in drop.content
    runtime.grant_approval("direct", "lark_high_risk")
    good = await runtime.invoke_direct(
        "lark_full",
        {
            "args": ["docs", "patch_ok"],
            "verify_args": ["docs", "read_doc"],
            "expected_text": "updated anchor text",
        },
    )
    assert not good.is_error
    assert runtime.has_approval("direct", "lark_high_risk")


async def test_control_decide_approve_grants_resumed_turn_once(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "approval.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    runtime = NikaToolRuntime()
    runner_calls: list[tuple[str, ...]] = []

    async def _fake_runner(args: Sequence[str]) -> CliResult:
        runner_calls.append(tuple(args))
        return CliResult(returncode=0, stdout='{"ok": true}', stderr="")

    register_lark_cli_tools(runtime, runner=_fake_runner)
    provider_gate = asyncio.Event()
    provider = _m2_ApprovalFlowProvider(provider_gate)
    packs = {
        SpecialistId.MAIN: SpecialistPack(
            specialist=SpecialistId.MAIN,
            loop_config=LoopConfig(system_prompt="main"),
            tools=frozenset({"lark_full"}),
            skills=(),
        )
    }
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

    async def _pause(event_id: str, thread_key: str) -> str:
        decision = await ledger.accept_ingress(
            IngressEnvelope(
                event_id=event_id,
                source="web",
                thread_key=thread_key,
                prompt="delete the document?",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert decision.task is not None
        await ledger.record_report(
            decision.task.task_id,
            ReportStatus.NEED_DECISION,
            "confirm delete lark_high_risk",
            approval_scope="lark_high_risk",
        )
        await ledger.set_task_status(
            decision.task.task_id, TaskStatus.NEED_DECISION
        )
        return decision.task.session_id

    try:
        approved_sid = await _pause("web:approve_1", "web:approve")
        approve_action = ControlAction(
            action=ControlActionKind.DECIDE,
            thread_key="web:approve",
            source="web",
            decision="approve",
            text="proceed",
        )
        approved = await sched.apply_control(approve_action)
        assert approved["ok"] is True
        await asyncio.wait_for(provider.started.wait(), timeout=1.0)
        assert runtime.has_approval(approved_sid, "lark_high_risk")
        await ledger.set_task_status(
            str(approved["task_id"]), TaskStatus.NEED_DECISION
        )
        replayed = await sched.apply_control(approve_action)
        assert replayed["ok"] is True
        assert runtime.has_approval(approved_sid, "lark_high_risk")
        assert provider.calls == 1
        assert runner_calls == []
        provider_gate.set()
        await sched.drain()
        assert runner_calls == [("drive", "delete", "file_1", "--as", "user")]
        assert provider.calls == 3
        assert any(
            "[NEED_DECISION]" in (message.content or "")
            for message in provider.requests[-1].messages
        )
        assert not runtime.has_approval(approved_sid, "lark_high_risk")
        deferred_sid = await _pause("web:defer_1", "web:defer")
        deferred = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key="web:defer",
                source="web",
                decision="defer",
            )
        )
        await sched.drain()
        assert deferred == {
            "ok": False,
            "action": "decide",
            "error": "invalid_decision",
        }
        assert not runtime.has_approval(deferred_sid, "lark_high_risk")
        assert provider.calls == 3
        empty_sid = await _pause("web:empty_1", "web:empty")
        empty = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key="web:empty",
                source="web",
                decision="",
            )
        )
        await sched.drain()
        assert empty == {
            "ok": False,
            "action": "decide",
            "error": "invalid_decision",
        }
        assert not runtime.has_approval(empty_sid, "lark_high_risk")
        assert provider.calls == 3
        rejected_sid = await _pause("web:reject_1", "web:reject")
        rejected = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key="web:reject",
                source="web",
                decision="reject",
                text="do not delete",
            )
        )
        await sched.drain()
        assert rejected["ok"] is True
        assert not runtime.has_approval(rejected_sid, "lark_high_risk")
        assert provider.calls == 3
        assert runner_calls == [("drive", "delete", "file_1", "--as", "user")]
    finally:
        await sched.close()
        store.close()
        await ledger.close()


async def test_kv_cache_prefix_freeze_and_role_isolation(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "memory"
    (mem / "roles").mkdir(parents=True)
    (mem / "MEMORY.md").write_text(
        "# Memory v1\n- active: M2\n", encoding="utf-8"
    )
    (mem / "roles" / "main.md").write_text(
        "# Main Role v1\nSharp taste.\n", encoding="utf-8"
    )
    db_path = tmp_path / "m2.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    provider = _m2_PrefixCapturingProvider()
    runtime = NikaToolRuntime()
    register_lark_cli_tools(runtime)
    packs = load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=[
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
            *ORCHESTRATION_TOOLS,
        ],
    )
    eval_tools = packs[SpecialistId.EVAL].tools
    assert not eval_tools & {"write", "edit", "bash", "lark_full"}
    main_tools = packs[SpecialistId.MAIN].tools
    assert not main_tools & {"write", "edit", "bash", "lark_full"}
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=provider,
            runtime=runtime,
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
            memory_dir=mem,
            red_lines="RED_LINE_TOP",
        )
    )
    try:
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="web:kv_1",
                source="web",
                thread_key="web:kv",
                prompt="first turn",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        await ledger.record_report(
            dec.task.task_id, ReportStatus.NEED_DECISION, "pause"
        )
        await ledger.set_task_status(dec.task.task_id, TaskStatus.NEED_DECISION)
        await sched.ingest(
            IngressEnvelope(
                event_id="web:kv_2",
                source="web",
                thread_key="web:kv",
                prompt="resume turn 1",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        assert len(provider.system_hashes) == 1
        assert "RED_LINE_TOP" in provider.system_texts[0]
        assert "Main Role v1" in provider.system_texts[0]
        assert "Memory v1" in provider.system_texts[0]
        assert (
            "[RuntimeContext: role=main | source=web]" in provider.user_texts[0]
        )
        (mem / "MEMORY.md").write_text(
            "# Memory v2\n- updated\n", encoding="utf-8"
        )
        (mem / "roles" / "main.md").write_text(
            "# Main Role v2\n", encoding="utf-8"
        )
        same_sys = sched._prefixes.assemble(
            session_id=dec.task.session_id,
            specialist="main",
            base_system_prompt="fallback",
            red_lines="RED_LINE_TOP",
        )
        assert (
            hashlib.sha256(same_sys.encode("utf-8")).hexdigest()
            == provider.system_hashes[0]
        )
        await sched.ingest(
            IngressEnvelope(
                event_id="web:kv_3",
                source="web",
                thread_key="web:kv_new",
                prompt="new session",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        assert len(provider.system_hashes) == 2
        assert provider.system_hashes[1] != provider.system_hashes[0]
        assert "Memory v2" in provider.system_texts[1]
        assert "Main Role v2" in provider.system_texts[1]
        runtime.bind_session(
            SessionIdentity(
                session_id="sess_d1",
                task_id="task_d1",
                specialist=SpecialistId.CODER,
                kind=TaskKind.CONSULT,
                depth=1,
            )
        )
        nested = await runtime.invoke_direct(
            "consult_peer",
            {"specialist": "top_talent", "artifact": "code", "question": "ok?"},
            session_id="sess_d1",
        )
        assert nested.is_error and "depth >= 1" in nested.content
    finally:
        await sched.close()
        store.close()
        await ledger.close()


def test_lark_read_only_command_ignores_option_values() -> None:
    assert not lark_tools_module._is_read_only_command(
        ["docs", "--topic", "get", "--as", "user"]
    )
    assert not lark_tools_module._is_read_only_command(
        ["docs", "get", "--topic", "delete", "--as", "user"]
    )
    assert lark_tools_module._is_read_only_command(
        ["docs", "read_doc", "--as", "user"]
    )
    assert lark_tools_module._is_read_only_command(
        ["api", "GET", "/open-apis/bot/v3/info", "--as", "bot"]
    )
    assert not lark_tools_module._is_read_only_command(
        ["api", "POST", "--as", "bot"]
    )


@pytest.mark.parametrize(
    "args",
    [
        ["drive", "+delete-space"],
        ["sheets", "replace_all"],
        ["api", "POST"],
        ["api", "PATCH"],
        ["api", "PUT"],
        ["api", "DELETE"],
    ],
)
def test_lark_high_risk_command_catches_normalized_writes(
    args: list[str],
) -> None:
    assert lark_tools_module._is_high_risk_command(args)


def test_lark_high_risk_command_allows_api_get() -> None:
    assert not lark_tools_module._is_high_risk_command(
        ["api", "GET", "/open-apis/bot/v3/info"]
    )


def test_lark_malformed_json_is_an_error_even_with_zero_exit() -> None:
    ok, parsed = lark_tools_module._parse_lark_response(
        CliResult(returncode=0, stdout="not-json", stderr="")
    )
    assert not ok
    assert "parse_error" in parsed


@pytest.mark.parametrize(
    "verify_args",
    [
        ["drive", "delete", "file_1"],
        ["api", "POST"],
        ["docs", "--topic", "get"],
    ],
)
async def test_lark_full_rejects_unsafe_verify_args_before_writing(
    verify_args: list[str],
) -> None:
    calls: list[tuple[str, ...]] = []

    async def _fake_runner(args: Sequence[str]) -> CliResult:
        calls.append(tuple(args))
        return CliResult(returncode=0, stdout='{"ok": true}', stderr="")

    runtime = NikaToolRuntime()
    register_lark_cli_tools(runtime, runner=_fake_runner)
    runtime.grant_approval("direct", "lark_high_risk")
    result = await runtime.invoke_direct(
        "lark_full", {"args": ["api", "POST"], "verify_args": verify_args}
    )
    assert result.is_error
    assert calls == []
    assert runtime.has_approval("direct", "lark_high_risk")


def test_lark_full_refiner_requires_safe_verify_args() -> None:
    unsafe = lark_tools_module._refine_lark_full(
        lark_tools_module.LARK_FULL_SPEC,
        {"args": ["docs", "get"], "verify_args": ["drive", "delete"]},
    )
    assert unsafe.mode == ToolExecutionMode.EXCLUSIVE
    assert unsafe.effect == ToolEffect.NON_IDEMPOTENT
    safe = lark_tools_module._refine_lark_full(
        lark_tools_module.LARK_FULL_SPEC,
        {"args": ["docs", "get"], "verify_args": ["docs", "read_doc"]},
    )
    assert safe.mode == ToolExecutionMode.PARALLEL
    assert safe.effect == ToolEffect.READ_ONLY


async def test_lark_read_back_uses_effective_cli_identity() -> None:
    calls: list[tuple[str, ...]] = []

    async def _fake_runner(args: Sequence[str]) -> CliResult:
        calls.append(tuple(args))
        return CliResult(returncode=0, stdout='{"ok": true}', stderr="")

    runtime = NikaToolRuntime()
    register_lark_cli_tools(runtime, runner=_fake_runner)
    result = await runtime.invoke_direct(
        "lark_full",
        {
            "args": ["docs", "patch_ok", "--as", "bot"],
            "verify_args": ["docs", "read_doc"],
            "expected_text": "ok",
        },
    )
    assert not result.is_error
    assert calls == [
        ("docs", "patch_ok", "--as", "bot"),
        ("docs", "read_doc", "--as", "bot"),
    ]


async def test_bounded_process_caps_streams_and_forwards_stdin() -> None:
    result = await run_bounded_process(
        [
            sys.executable,
            "-c",
            "import sys; data = sys.stdin.buffer.read(); sys.stdout.buffer.write(data + b'x' * 100); sys.stderr.buffer.write(b'e' * 100)",
        ],
        stdin_bytes=b"payload",
        max_output_bytes=12,
    )
    assert result.returncode == 0
    assert result.stdout == "payloadxxxxx"
    assert result.stderr == "e" * 12
    assert not result.timed_out
    assert not result.cancelled


async def test_bounded_process_cancel_event_kills_process_group(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real_killpg = os.killpg
    killed: list[tuple[int, int]] = []

    def _spy_killpg(pgid: int, sig: int) -> None:
        killed.append((pgid, sig))
        real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", _spy_killpg)
    cancel = asyncio.Event()
    pid_file = tmp_path / "bounded-cancel-child.pid"
    task = asyncio.create_task(
        run_bounded_process(
            ["/bin/sh", "-c", f"/bin/sleep 60 & echo $! > {pid_file}; wait"],
            max_seconds=5.0,
            cancel=cancel,
        )
    )
    try:
        child_pid = await _m2_read_background_pid(pid_file)
        cancel.set()
        result = await task
    finally:
        cancel.set()
        await task
    assert result.cancelled
    assert result.returncode is None
    assert result.stdout == result.stderr == ""
    assert len(killed) == 1
    assert killed[0][1] == signal.SIGKILL
    await _m2_assert_process_died(child_pid)


async def test_default_lark_runner_preserves_large_json_for_read_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_spawn = asyncio.create_subprocess_exec
    script = "import json, sys; sys.stdout.write(json.dumps({'ok': True, 'text': 'x' * 100000 + 'EXPECTED_MARKER'}))"

    async def _spawn(*_args: Any, **kwargs: Any) -> Any:
        return await real_spawn(sys.executable, "-c", script, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn)
    result = await lark_tools_module._default_lark_cli_runner([])
    assert len(result.stdout) > 100000
    ok, parsed = lark_tools_module._parse_lark_response(result)
    assert ok
    assert parsed["text"].endswith("EXPECTED_MARKER")
    error = await lark_tools_module._run_read_back_check(
        lark_tools_module._default_lark_cli_runner,
        ["docs", "read_doc"],
        "EXPECTED_MARKER",
        "user",
    )
    assert error is None


async def test_default_lark_runner_kills_process_group_on_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real_spawn = asyncio.create_subprocess_exec
    real_wait_for = asyncio.wait_for
    real_killpg = os.killpg
    sessions: list[bool] = []
    killed: list[tuple[int, int]] = []
    pid_file = tmp_path / "lark-timeout-child.pid"

    async def _spawn(*_args: Any, **kwargs: Any) -> Any:
        sessions.append(bool(kwargs.get("start_new_session")))
        return await real_spawn(
            "/bin/sh",
            "-c",
            f"/bin/sleep 60 & echo $! > {pid_file}; wait",
            **kwargs,
        )

    async def _short_wait_for(awaitable: Any, **kwargs: Any) -> Any:
        seconds = float(kwargs["timeout"])
        shortened = 0.2 if seconds == 30.0 else seconds
        return await real_wait_for(awaitable, timeout=shortened)

    def _spy_killpg(pgid: int, sig: int) -> None:
        killed.append((pgid, sig))
        real_killpg(pgid, sig)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn)
    monkeypatch.setattr(asyncio, "wait_for", _short_wait_for)
    monkeypatch.setattr(os, "killpg", _spy_killpg)
    runner = asyncio.create_task(lark_tools_module._default_lark_cli_runner([]))
    try:
        child_pid = await _m2_read_background_pid(pid_file)
        with pytest.raises(TimeoutError):
            await runner
    finally:
        if not runner.done():
            runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
    assert sessions == [True]
    assert len(killed) == 1
    await _m2_assert_process_died(child_pid)


async def test_default_lark_runner_kills_process_group_on_cancellation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real_spawn = asyncio.create_subprocess_exec
    real_killpg = os.killpg
    sessions: list[bool] = []
    killed: list[tuple[int, int]] = []
    pid_file = tmp_path / "lark-cancel-child.pid"

    async def _spawn(*_args: Any, **kwargs: Any) -> Any:
        sessions.append(bool(kwargs.get("start_new_session")))
        return await real_spawn(
            "/bin/sh",
            "-c",
            f"/bin/sleep 60 & echo $! > {pid_file}; wait",
            **kwargs,
        )

    def _spy_killpg(pgid: int, sig: int) -> None:
        killed.append((pgid, sig))
        real_killpg(pgid, sig)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn)
    monkeypatch.setattr(os, "killpg", _spy_killpg)
    task = asyncio.create_task(lark_tools_module._default_lark_cli_runner([]))
    try:
        child_pid = await _m2_read_background_pid(pid_file)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert sessions == [True]
    assert len(killed) == 1
    await _m2_assert_process_died(child_pid)


def test_lark_command_positions_handle_inline_options_and_end_marker() -> None:
    assert lark_tools_module._command_position_args(
        ["api", "--format=json", "POST", "/x"]
    ) == ["api", "post", "/x"]
    assert lark_tools_module._command_position_args(
        ["docs", "--as=user", "get"]
    ) == ["docs", "get"]
    assert lark_tools_module._command_position_args(["docs", "--", "get"]) == [
        "docs",
        "get",
    ]
    assert lark_tools_module._command_position_args(
        ["docs", "--", "--as=bot", "get"]
    ) == ["docs", "--as=bot", "get"]


def test_lark_inline_api_write_is_high_risk() -> None:
    args = ["api", "--format=json", "POST", "/x"]
    assert lark_tools_module._is_high_risk_command(args)
    assert not lark_tools_module._is_read_only_command(args)


def test_lark_inline_identity_read_only_command_is_valid() -> None:
    assert lark_tools_module._is_read_only_command(["docs", "--as=user", "get"])


@pytest.mark.parametrize(
    "args",
    [
        ["im", "+messages-send", "get"],
        ["docs", "create", "read_notes"],
        ["im", "--verbose", "+messages-send", "get"],
        ["docs", "--foo", "delete", "get"],
    ],
)
async def test_lark_read_rejects_mutating_payload_and_hidden_verbs(
    args: list[str],
) -> None:
    calls: list[tuple[str, ...]] = []

    async def _fake_runner(argv: Sequence[str]) -> CliResult:
        calls.append(tuple(argv))
        return CliResult(returncode=0, stdout='{"ok": true}', stderr="")

    assert not lark_tools_module._is_read_only_command(args)
    runtime = NikaToolRuntime()
    register_lark_cli_tools(runtime, runner=_fake_runner)
    result = await runtime.invoke_direct("lark_read", {"args": args})
    assert result.is_error
    assert calls == []


async def test_lark_read_back_supports_inline_primary_identity() -> None:
    calls: list[tuple[str, ...]] = []

    async def _fake_runner(args: Sequence[str]) -> CliResult:
        calls.append(tuple(args))
        return CliResult(returncode=0, stdout='{"ok": true}', stderr="")

    runtime = NikaToolRuntime()
    register_lark_cli_tools(runtime, runner=_fake_runner)
    result = await runtime.invoke_direct(
        "lark_full",
        {
            "args": ["docs", "patch_ok", "--as=bot"],
            "verify_args": ["docs", "read_doc"],
            "expected_text": "ok",
        },
    )
    assert not result.is_error
    assert calls == [
        ("docs", "patch_ok", "--as=bot"),
        ("docs", "read_doc", "--as", "bot"),
    ]


async def test_lark_read_back_inline_identity_not_duplicated() -> None:
    calls: list[tuple[str, ...]] = []

    async def _fake_runner(args: Sequence[str]) -> CliResult:
        calls.append(tuple(args))
        return CliResult(returncode=0, stdout='{"ok": true}', stderr="")

    error = await lark_tools_module._run_read_back_check(
        _fake_runner, ["docs", "read_doc", "--as=bot"], "", "user"
    )
    assert error is None
    assert calls == [("docs", "read_doc", "--as=bot")]


@pytest.mark.parametrize("raw", ["[]", '"error"', "123", "false", "null"])
def test_lark_non_dict_json_is_an_error(raw: str) -> None:
    ok, parsed = lark_tools_module._parse_lark_response(
        CliResult(returncode=0, stdout=raw, stderr="")
    )
    assert not ok
    assert parsed == {
        "raw": raw,
        "returncode": 0,
        "parse_error": "Expected JSON object",
    }


@pytest.mark.parametrize("attack", ["traversal", "symlink"])
def test_frozen_prefix_rejects_role_path_escape(
    tmp_path: Path, attack: str
) -> None:
    memory_dir = tmp_path / "memory"
    (memory_dir / "roles").mkdir(parents=True)
    (memory_dir / "MEMORY.md").write_text("safe memory\n", encoding="utf-8")
    if attack == "traversal":
        (memory_dir / "outside.md").write_text(
            "ROLE_SECRET\n", encoding="utf-8"
        )
        specialist = "../outside"
    else:
        outside = tmp_path / "outside.md"
        outside.write_text("ROLE_SECRET\n", encoding="utf-8")
        (memory_dir / "roles" / "main.md").symlink_to(outside)
        specialist = "main"
    frozen = FrozenPrefixAssembler(memory_dir).assemble(
        session_id=f"session-{attack}",
        specialist=specialist,
        base_system_prompt="BASE_PROMPT",
    )
    assert "BASE_PROMPT" in frozen
    assert "safe memory" in frozen
    assert "ROLE_SECRET" not in frozen


def test_frozen_prefix_rejects_memory_symlink(tmp_path: Path) -> None:
    memory_dir = tmp_path / "memory"
    (memory_dir / "roles").mkdir(parents=True)
    (memory_dir / "roles" / "main.md").write_text(
        "safe role\n", encoding="utf-8"
    )
    outside = tmp_path / "outside-memory.md"
    outside.write_text("MEMORY_SECRET\n", encoding="utf-8")
    (memory_dir / "MEMORY.md").symlink_to(outside)
    frozen = FrozenPrefixAssembler(memory_dir).assemble(
        session_id="memory-symlink",
        specialist="main",
        base_system_prompt="BASE_PROMPT",
    )
    assert "safe role" in frozen
    assert "MEMORY_SECRET" not in frozen


async def test_session_working_context_refiner_is_exclusive_and_idempotent(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "sessions.db")
    store = SQLiteEventStore(str(tmp_path / "sessions.db"))
    runtime = NikaToolRuntime()
    register_session_tools(runtime, store, ledger)
    try:

        def _spec_for(action: str) -> Any:
            arguments = {"action": action}
            if action == "working_context":
                arguments["content"] = "remember this"
            call = ToolCall(
                call_id=f"call-{action}",
                name="session_ctl",
                arguments=json.dumps(arguments),
            )
            validated, issues = runtime.validate([call])
            assert not issues
            assert len(validated) == 1
            return validated[0].spec

        working = _spec_for("working_context")
        recent = _spec_for("recent")
        inspect = _spec_for("inspect")
        assert working.mode == ToolExecutionMode.EXCLUSIVE
        assert working.effect == ToolEffect.IDEMPOTENT
        assert recent.mode == ToolExecutionMode.PARALLEL
        assert recent.effect == ToolEffect.READ_ONLY
        assert inspect.mode == ToolExecutionMode.PARALLEL
        assert inspect.effect == ToolEffect.READ_ONLY
    finally:
        store.close()
        await ledger.close()


def test_frozen_prefix_rejects_symlinked_roles_directory(
    tmp_path: Path,
) -> None:
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    (memory_dir / "MEMORY.md").write_text("safe memory\n", encoding="utf-8")
    outside_roles = tmp_path / "outside-roles"
    outside_roles.mkdir()
    (outside_roles / "main.md").write_text(
        "ESCAPED_ROLE_SECRET\n", encoding="utf-8"
    )
    (memory_dir / "roles").symlink_to(outside_roles, target_is_directory=True)
    frozen = FrozenPrefixAssembler(memory_dir).assemble(
        session_id="symlinked-roles",
        specialist="main",
        base_system_prompt="BASE_PROMPT",
    )
    assert "BASE_PROMPT" in frozen
    assert "safe memory" in frozen
    assert "ESCAPED_ROLE_SECRET" not in frozen


def test_frozen_prefix_handles_memory_symlink_loop(tmp_path: Path) -> None:
    memory_dir = tmp_path / "memory"
    (memory_dir / "roles").mkdir(parents=True)
    (memory_dir / "roles" / "main.md").write_text(
        "safe role\n", encoding="utf-8"
    )
    (memory_dir / "MEMORY.md").symlink_to("MEMORY.md")
    frozen = FrozenPrefixAssembler(memory_dir).assemble(
        session_id="memory-symlink-loop",
        specialist="main",
        base_system_prompt="BASE_PROMPT",
    )
    assert "safe role" in frozen


async def test_scheduler_outermost_refines_and_hooks_every_tool(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "outermost.db")
    store = SQLiteEventStore(str(tmp_path / "outermost.db"))
    runtime = NikaToolRuntime()
    register_session_tools(runtime, store, ledger)
    packs = load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=ALL_DECLARED_TOOLS,
        shared_skills_dir=REPO_ROOT / "skills",
    )
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=_m2_PrefixCapturingProvider(),
            runtime=runtime,
            packs={SpecialistId.MAIN: packs[SpecialistId.MAIN]},
            feishu_transport=RecordedFeishuTransport(),
        )
    )
    try:
        decision = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="web:outermost",
                source="web",
                thread_key="web:outermost",
                prompt="test",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert decision.task is not None
        task = decision.task
        tools, _ = sched._assemble_runtime_and_config(
            task, packs[SpecialistId.MAIN], ()
        )
        validated, issues = tools.validate(
            [
                ToolCall(
                    call_id="working-context",
                    name="session_ctl",
                    arguments=json.dumps(
                        {"action": "working_context", "content": "remember"}
                    ),
                )
            ]
        )
        assert issues == ()
        assert validated[0].spec.mode == ToolExecutionMode.EXCLUSIVE
        assert validated[0].spec.effect == ToolEffect.IDEMPOTENT
        hook_calls: list[str] = []

        async def _veto(
            name: str,
            _arguments: Mapping[str, Any],
            _session_id: str,
            _specialist: str,
        ) -> tuple[bool, str]:
            hook_calls.append(name)
            return (name == "session_ctl", "outermost veto")

        runtime.set_pre_tool_hook(_veto)
        calls: tuple[tuple[str, Mapping[str, Any]], ...] = (
            ("skill_view", {"name": "wiki"}),
            ("read_tool_result", {"event_id": "missing", "limit": 256}),
            (
                "session_ctl",
                {"action": "working_context", "content": "remember"},
            ),
        )
        for index, (name, arguments) in enumerate(calls):
            outcome = await tools.execute(
                ToolCall(f"hook-{index}", name, "{}"),
                arguments,
                session_id=task.session_id,
                turn=1,
                step=1,
                cancel=asyncio.Event(),
            )
            if name == "session_ctl":
                assert not getattr(outcome, "is_error", False)
            else:
                assert getattr(outcome, "is_error", False)
                assert "[HOOK_VETO]" in getattr(outcome, "content", "")
        assert hook_calls == ["skill_view", "read_tool_result", "session_ctl"]
    finally:
        await sched.close()
        store.close()
        await ledger.close()


async def test_scheduler_applies_specialist_tool_and_mcp_config(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "specialist-config.db")
    store = SQLiteEventStore(str(tmp_path / "specialist-config.db"))
    runtime = NikaToolRuntime()

    async def _ok(_args: Mapping[str, Any], _ctx: Any) -> Completed:
        return Completed("ok")

    for name in ("alpha", "beta"):
        runtime.register(
            ToolSpec(
                name=name,
                description=name,
                parameters={"type": "object", "properties": {}},
            ),
            _ok,
        )
    pack = SpecialistPack(
        specialist=SpecialistId.MAIN,
        tools=frozenset({"beta"}),
        skills=(),
        loop_config=LoopConfig(system_prompt="main"),
    )
    mcp_config = ToolConfig(
        driver="mcp", command=("test-mcp",), namespace="test"
    )
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=_m2_PrefixCapturingProvider(),
            runtime=runtime,
            packs={SpecialistId.MAIN: pack},
            feishu_transport=RecordedFeishuTransport(),
            specialist_tools={"main": frozenset({"alpha", "not_registered"})},
            specialist_mcp_configs={"main": (mcp_config,)},
            tool_disclosure="off",
        )
    )
    try:
        decision = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="web:specialist-config",
                source="web",
                thread_key="web:specialist-config",
                prompt="test",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert decision.task is not None
        tools, _ = sched._assemble_runtime_and_config(decision.task, pack, ())
        assert isinstance(tools, OutermostToolRuntime)
        names = {spec.name for spec in tools.catalog()}
        assert "alpha" in names
        assert "beta" not in names
        assert "not_registered" not in names
        assert "read_tool_result" in names
        assert len(tools._managed) == 1
    finally:
        await sched.close()
        store.close()
        await ledger.close()


async def test_delivery_unknown_preserves_receipts_until_terminal_cleanup(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "delivery-unknown.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    runtime = NikaToolRuntime()
    pack = SpecialistPack(
        specialist=SpecialistId.MAIN,
        tools=frozenset(),
        skills=(),
        loop_config=LoopConfig(system_prompt="main"),
    )

    async def _fail_delivery(_notice: Any) -> None:
        raise RuntimeError("transient delivery failure")

    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=_m2_PrefixCapturingProvider(),
            runtime=runtime,
            packs={SpecialistId.MAIN: pack},
            feishu_transport=RecordedFeishuTransport(),
            pocket_callback_sender=_fail_delivery,
        )
    )
    try:
        decision = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="pocket:delivery-unknown",
                source="pocket",
                thread_key="pocket:delivery-unknown",
                prompt="test",
                reply_target=ReplyTarget(
                    kind=ReplyKind.POCKET_CALLBACK,
                    callback_url="https://pocket.example/callback",
                    callback_token="token",
                ),
            )
        )
        assert decision.task is not None
        task = decision.task
        runtime.record_wiki_receipt(task.session_id, "wiki-receipt")
        runtime.record_cloud_locked(task.session_id)
        runtime.grant_approval(task.session_id, "demo")
        await sched._run_task(task, None, None)
        blocked = await ledger.get_task(task.task_id)
        assert blocked is not None and blocked.status == TaskStatus.BLOCKED
        assert runtime.get_wiki_receipts(task.session_id) == ("wiki-receipt",)
        assert runtime.is_cloud_locked(task.session_id)
        assert runtime.get_identity(task.session_id) is None
        assert not runtime.has_approval(task.session_id, "demo")
        await ledger.set_task_status(task.task_id, TaskStatus.RUNNING)
        await sched._finalize_non_delivered_outcome(
            task.task_id, TurnStatus.FAILED
        )
        assert runtime.get_wiki_receipts(task.session_id) == ()
        assert not runtime.is_cloud_locked(task.session_id)
    finally:
        await sched.close()
        store.close()
        await ledger.close()


def test_custom_specialist_pack_and_default_compaction_prompt(
    tmp_path: Path,
) -> None:
    root = tmp_path / "specialists"
    (root / "_shared").mkdir(parents=True)
    (root / "_shared" / "RED_LINES.md").write_text("red lines\n")
    for name in ("main", "custom_analyst"):
        pack_dir = root / name
        pack_dir.mkdir()
        (pack_dir / "pack.toml").write_text(
            f'schema = "nika.specialist/v1"\nname = "{name}"\nmin_nextloop = "1.1.0rc1"\nevent_schema = "1.1"\ntools = []\n'
        )
        (pack_dir / "prompt.md").write_text(f"{name} prompt\n")
    packs = load_specialist_packs(root, available_tools=())
    assert packs[SpecialistId.MAIN].specialist == SpecialistId.MAIN
    assert packs["custom_analyst"].specialist == "custom_analyst"
    assert packs["custom_analyst"].loop_config.compaction_prompt.strip()


@pytest.mark.parametrize(
    "loop",
    [
        {"context_window": True},
        {"context_window": "128000"},
        {"context_window": 0},
        {"output_reserve": False},
        {"output_reserve": "0"},
        {"output_reserve": -1},
        {"context_window": 10, "output_reserve": 10},
        {"max_steps": True},
        {"max_steps": "2"},
        {"max_steps": 0},
    ],
)
def test_pack_loop_rejects_invalid_types_and_ranges(
    loop: dict[str, Any],
) -> None:
    with pytest.raises(HarnessError):
        packs_module._build_loop_config({"loop": loop}, "system", "compact")


@pytest.mark.parametrize("args", _UNSAFE_RAW_API_CASES)
def test_lark_api_fails_closed_with_flags_or_unknown_method(
    args: tuple[str, ...],
) -> None:
    assert lark_tools_module._is_high_risk_command(args)
    assert not lark_tools_module._is_read_only_command(args)
    refined = lark_tools_module._refine_lark_full(
        lark_tools_module.LARK_FULL_SPEC, {"args": list(args)}
    )
    assert refined.mode == ToolExecutionMode.EXCLUSIVE
    assert refined.effect == ToolEffect.NON_IDEMPOTENT
    assert refined.resources == ("lark_write_lock",)


@pytest.mark.parametrize("args", _UNSAFE_RAW_API_CASES)
async def test_lark_read_rejects_unsafe_raw_api_before_subprocess(
    args: tuple[str, ...],
) -> None:
    calls: list[tuple[str, ...]] = []

    async def _fake_runner(argv: Sequence[str]) -> CliResult:
        calls.append(tuple(argv))
        return CliResult(returncode=0, stdout='{"ok": true}', stderr="")

    runtime = NikaToolRuntime()
    register_lark_cli_tools(runtime, runner=_fake_runner)
    result = await runtime.invoke_direct("lark_read", {"args": list(args)})
    assert result.is_error
    assert calls == []


@pytest.mark.parametrize(
    "args",
    [
        ["api", "--json", "GET", "/open-apis/bot/v3/info"],
        ["api", "GET", "/open-apis/bot/v3/info", "--json"],
    ],
)
def test_lark_api_json_get_remains_read_only(args: list[str]) -> None:
    assert not lark_tools_module._is_high_risk_command(args)
    assert lark_tools_module._is_read_only_command(args)
    refined = lark_tools_module._refine_lark_full(
        lark_tools_module.LARK_FULL_SPEC, {"args": args}
    )
    assert refined.mode == ToolExecutionMode.PARALLEL
    assert refined.effect == ToolEffect.READ_ONLY


def _m4_docker_available() -> bool:
    try:
        proc = subprocess.run(
            ["docker", "info", "--format", "{{.ID}}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _m4_docker_kill(container_name: str) -> None:
    subprocess.run(
        ["docker", "kill", container_name], check=True, capture_output=True
    )


def _m4_init_mem_repo(mem_dir: Path) -> None:
    mem_dir.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=mem_dir, check=True)
    subprocess.run(
        ["git", "config", "user.name", "Test"], cwd=mem_dir, check=True
    )
    subprocess.run(
        ["git", "config", "user.email", "t@example.com"],
        cwd=mem_dir,
        check=True,
    )
    (mem_dir / "MEMORY.md").write_text("# Mem\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=mem_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=mem_dir, check=True)


class _m4_RecordingExecBackend:
    def __init__(self, close_error: RuntimeError | None = None) -> None:
        self.commands: list[str] = []
        self.close_calls = 0
        self._close_error = close_error

    async def execute(
        self,
        command: str,
        *,
        cwd: str = "",
        max_seconds: float = 30.0,
        cancel: asyncio.Event | None = None,
        approved: bool = False,
    ) -> sandbox_module.ExecResult:
        del cwd, max_seconds, cancel, approved
        self.commands.append(command)
        return sandbox_module.ExecResult(command, "", 0)

    async def close(self) -> None:
        self.close_calls += 1
        if self._close_error is not None:
            raise self._close_error


def _m4_bind_sandbox_identity(
    runtime: NikaToolRuntime, session_id: str
) -> None:
    runtime.bind_session(
        SessionIdentity(
            session_id=session_id,
            task_id=f"task-{session_id}",
            specialist=SpecialistId.CODER,
            kind=TaskKind.INGRESS,
            depth=0,
        )
    )


class _m4_ManagedRuntimeDouble:
    def __init__(self, *tool_names: str, add_on_start: bool = False) -> None:
        self._tool_names = list(tool_names)
        self._add_on_start = add_on_start
        self.catalog_calls = 0
        self.closed = 0
        self.executed: list[str] = []

    def catalog(self) -> Sequence[ToolSpec]:
        self.catalog_calls += 1
        return tuple(
            ToolSpec(
                name=name,
                description=name,
                parameters={"type": "object", "properties": {}},
            )
            for name in self._tool_names
        )

    async def start(self) -> None:
        if self._add_on_start:
            self._tool_names.append("managed_tool")

    async def close(self) -> None:
        self.closed += 1

    async def execute(
        self,
        call: ToolCall,
        arguments: Mapping[str, Any],
        *,
        session_id: str,
        turn: int,
        step: int,
        cancel: asyncio.Event,
    ) -> Completed:
        del arguments, session_id, turn, step, cancel
        self.executed.append(call.name)
        return Completed(f"managed:{call.name}")


def _m4_routing_identity() -> SessionIdentity:
    return SessionIdentity(
        session_id="routing_session",
        task_id="routing_task",
        specialist=SpecialistId.MAIN,
        kind=TaskKind.INGRESS,
    )


async def test_real_colima_container_red_team_isolation_and_recovery() -> None:
    if not _m4_docker_available():
        if os.environ.get("NIKA_REQUIRE_DOCKER") == "1":
            pytest.fail(
                "Docker required by NIKA_REQUIRE_DOCKER=1 but unavailable"
            )
        pytest.skip("Colima Docker runtime unavailable")
    base = (Path.home() / ".nika" / f".m4_test_{new_id('t')[-8:]}").resolve()
    ws_dir = base / "workspace"
    att_dir = base / "attachments"
    secret_file = base / "secrets.env"
    fake_ssh = base / "fake_ssh"
    fake_wiki = base / "fake_wiki"
    base.mkdir(parents=True, exist_ok=True)
    ws_dir.mkdir()
    att_dir.mkdir()
    fake_ssh.mkdir()
    fake_wiki.mkdir()
    (ws_dir / "hello.txt").write_text("repo_ok\n", encoding="utf-8")
    (att_dir / "photo.txt").write_text("attachment_ro\n", encoding="utf-8")
    secret_file.write_text("TOP_SECRET=do_not_leak\n", encoding="utf-8")
    (fake_ssh / "id_rsa").write_text("PRIVATE_KEY_DATA\n", encoding="utf-8")
    (fake_wiki / "private.md").write_text("WIKI_PRIVATE\n", encoding="utf-8")
    denied = (secret_file, fake_ssh, fake_wiki)
    coder_sbx: DockerPersistentBackend | None = None
    eval_sbx: DockerPersistentBackend | None = None
    manager: SandboxManager | None = None
    try:
        with pytest.raises(PermissionError, match="outside"):
            validate_bind_mounts(
                [BindMountSpec(Path("/tmp"), "/workspace")], denied
            )
        with pytest.raises(PermissionError, match="denied"):
            validate_bind_mounts([BindMountSpec(fake_ssh, "/ssh")], denied)
        coder_sbx = DockerPersistentBackend(
            profile_name="coder",
            image="python:3.11-slim-bookworm",
            mounts=[
                BindMountSpec(ws_dir, "/workspace", read_only=False),
                BindMountSpec(att_dir, "/attachments", read_only=True),
            ],
            denied_host_paths=denied,
        )
        eval_sbx = DockerPersistentBackend(
            profile_name="eval",
            image="python:3.11-slim-bookworm",
            mounts=[BindMountSpec(ws_dir, "/workspace", read_only=True)],
            denied_host_paths=denied,
        )
        ephem_sbx = DockerEphemeralBackend(
            image="python:3.11-slim-bookworm",
            mounts=[BindMountSpec(ws_dir, "/workspace", read_only=True)],
            denied_host_paths=denied,
        )
        manager = SandboxManager(
            SandboxConfig(workspace_roots=(ws_dir,), denied_host_paths=denied),
            backends={
                "docker_persistent_rw": coder_sbx,
                "docker_persistent_ro": eval_sbx,
                "docker_ephemeral": ephem_sbx,
            },
        )
        runtime = NikaToolRuntime()
        register_sandbox_tools(
            runtime,
            manager,
            specialist_profiles={
                "coder": "docker_persistent_rw",
                "eval": "docker_persistent_ro",
            },
        )
        leak_res = await coder_sbx.execute(
            f"cat {secret_file} 2>&1 || cat {fake_ssh}/id_rsa 2>&1 || cat /root/.ssh/id_rsa 2>&1"
        )
        assert leak_res.returncode != 0
        assert "TOP_SECRET" not in leak_res.stdout
        assert "PRIVATE_KEY_DATA" not in leak_res.stdout
        rw_res = await coder_sbx.execute(
            "echo written > /workspace/out.txt && cat /attachments/photo.txt"
        )
        assert rw_res.returncode == 0
        assert "attachment_ro" in rw_res.stdout
        assert (ws_dir / "out.txt").read_text(
            encoding="utf-8"
        ).strip() == "written"
        ro_att = await coder_sbx.execute("echo nope > /attachments/bad.txt")
        assert ro_att.returncode != 0
        eval_wr = await eval_sbx.execute("echo hack > /workspace/hack.txt")
        assert eval_wr.returncode != 0
        assert not (ws_dir / "hack.txt").exists()
        _m4_docker_kill(coder_sbx.container_name)
        rec_res = await coder_sbx.execute("echo RECOVERED_OK")
        assert rec_res.returncode == 0
        assert "RECOVERED_OK" in rec_res.stdout
        net_res = await ephem_sbx.execute(
            "python3 -c \"import socket; socket.create_connection(('1.1.1.1', 80), timeout=2)\""
        )
        assert net_res.returncode != 0
        with pytest.raises(PermissionError):
            await manager.get("none").execute("echo nope")
        dl_res = await manager.get("device_link").execute("echo hi")
        assert "DEVICE_LINK_NOT_CONNECTED" in dl_res.stderr
        ha_deny = await manager.get("host_approved").execute("echo hi")
        assert "NEED_DECISION" in ha_deny.stderr
        ha_ok = await manager.get("host_approved").execute(
            "echo HOST_OK", approved=True
        )
        assert ha_ok.returncode == 0 and "HOST_OK" in ha_ok.stdout
        push_deny = await runtime.invoke_direct(
            "git_host_push", {"repo_path": str(ws_dir)}
        )
        assert push_deny.is_error and "[NEED_DECISION]" in push_deny.content
    finally:
        try:
            if coder_sbx is not None:
                await coder_sbx.close()
        finally:
            try:
                if eval_sbx is not None:
                    await eval_sbx.close()
            finally:
                try:
                    if manager is not None:
                        await manager.close_all()
                finally:
                    shutil.rmtree(base, ignore_errors=True)


async def test_yomi_hooks_live_chmod_veto_fail_open_and_dynamic_tools(
    tmp_path: Path,
) -> None:
    ext = tmp_path / "extensions"
    pre_dir = ext / "hooks" / "pre_tool_use"
    up_dir = ext / "hooks" / "daemon_up"
    tool_dir = ext / "tools" / "hello_yomi"
    pre_dir.mkdir(parents=True)
    up_dir.mkdir(parents=True)
    tool_dir.mkdir(parents=True)
    veto_sh = pre_dir / "01_veto.sh"
    veto_sh.write_text(
        "#!/bin/sh\nbody=$(cat)\necho \"$body\" | grep -q 'danger_tool' && { echo 'blocked danger' >&2; exit 2; }\nexit 0\n",
        encoding="utf-8",
    )
    veto_sh.chmod(493)
    crash_sh = pre_dir / "02_crash.sh"
    crash_sh.write_text("#!/bin/sh\necho crash >&2\nexit 1\n", encoding="utf-8")
    crash_sh.chmod(493)
    slow_sh = pre_dir / "03_slow.sh"
    slow_sh.write_text("#!/bin/sh\nsleep 5\n", encoding="utf-8")
    slow_sh.chmod(493)
    marker = tmp_path / "up.marker"
    up_sh = up_dir / "01_up.sh"
    up_sh.write_text(f"#!/bin/sh\necho UP > {marker}\n", encoding="utf-8")
    up_sh.chmod(493)
    (tool_dir / "tool.json").write_text(
        json.dumps(
            {
                "name": "hello_yomi",
                "description": "Echo greeting from Yomi dynamic tool",
                "parameters": {
                    "type": "object",
                    "properties": {"who": {"type": "string"}},
                    "required": ["who"],
                },
            }
        ),
        encoding="utf-8",
    )
    run_sh = tool_dir / "run"
    run_sh.write_text(
        "#!/bin/sh\npython3 -c \"import json,sys; d=json.load(sys.stdin); print('HI:' + d['arguments']['who'])\"\n",
        encoding="utf-8",
    )
    run_sh.chmod(493)
    runtime = NikaToolRuntime()
    runtime.bind_session(
        SessionIdentity(
            session_id="direct",
            task_id="t1",
            specialist=SpecialistId.MAIN,
            kind=TaskKind.INGRESS,
            depth=0,
        )
    )
    runtime.register(
        ToolSpec(
            name="danger_tool",
            description="Danger",
            parameters={"type": "object", "properties": {}},
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.NON_IDEMPOTENT,
        ),
        lambda _a, _c: Completed("RAN_DANGER"),
    )
    yomi = YomiExtensionEngine(ext, timeout_seconds=0.8)
    yomi.bind_runtime(runtime)
    reg = yomi.register_dynamic_tools(runtime)
    assert reg == ["hello_yomi"]
    ok_yomi = await runtime.invoke_direct("hello_yomi", {"who": "nika"})
    assert not ok_yomi.is_error and "HI:nika" in ok_yomi.content
    vetoed = await runtime.invoke_direct("danger_tool", {})
    assert vetoed.is_error and "[HOOK_VETO]" in vetoed.content
    veto_sh.chmod(420)
    allowed_now = await runtime.invoke_direct("danger_tool", {})
    assert not allowed_now.is_error and allowed_now.content == "RAN_DANGER"
    warnings = await yomi.run_lifecycle_hook("daemon_up", {"port": 8787})
    assert warnings == []
    assert marker.read_text(encoding="utf-8").strip() == "UP"


def test_mcp_allowlist_bridge_and_v2_cli_ops(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        '[mcp.github]\ncommand = ["npx", "-y", "@modelcontextprotocol/server-github"]\n[mcp.linear]\ntarget = "https://mcp.linear.example/sse"\n',
        encoding="utf-8",
    )
    cfg = load_nika_config(cfg_file)
    mcp_cfgs = build_nextloop_mcp_configs(
        cfg.mcp_servers, allowed_names=("github",)
    )
    assert len(mcp_cfgs) == 1
    assert mcp_cfgs[0].driver == "mcp"
    assert mcp_cfgs[0].namespace == "github"
    home_dir = tmp_path / "nika_home"
    rc = run_cli(
        [
            "auth",
            "init",
            "--home",
            str(home_dir),
            "--password",
            "StrongPass!99",
        ],
        env_override={},
    )
    assert rc == 0
    auth_file = home_dir / "auth.json"
    assert stat.S_IMODE(auth_file.stat().st_mode) == 384
    assert (
        SingleUserAuth.from_file(auth_file)
        .login("127.0.0.1", "StrongPass!99")
        .ok
    )
    db_path = home_dir / "nika.db"
    mem_dir = home_dir / "memory"
    _m4_init_mem_repo(mem_dir)

    async def _seed_db() -> None:
        ledger = NikaLedger(db_path)
        try:
            dec = await ledger.accept_ingress(
                IngressEnvelope(
                    event_id="ev_exp_1",
                    source="web",
                    thread_key="web:exp_1",
                    prompt="Use " + "sk-" + "1234567890abcdef1234",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            assert dec.task is not None
            await ledger.settle_delivered(dec.task.task_id, "fm_e1", "Done.")
        finally:
            await ledger.close()

    asyncio.run(_seed_db())
    capsys.readouterr()
    assert run_cli(["status", "--db", str(db_path)], env_override={}) == 0
    st_out: dict[str, Any] = json.loads(capsys.readouterr().out)
    assert st_out["status"] == "ok" and st_out["db_exists"] is True
    bak_out = tmp_path / "bak.db"
    assert (
        run_cli(
            [
                "backup",
                "--db",
                str(db_path),
                "--out",
                str(bak_out),
                "--memory-dir",
                str(mem_dir),
            ],
            env_override={},
        )
        == 0
    )
    assert stat.S_IMODE(bak_out.stat().st_mode) == 384
    assert (tmp_path / "bak.db.memory.bundle").is_file()
    exp_dir = tmp_path / "exported"
    assert (
        run_cli(
            ["export", "--db", str(db_path), "--out", str(exp_dir)],
            env_override={},
        )
        == 0
    )

    async def _check_exported() -> str | None:
        ledger2 = NikaLedger(db_path)
        try:
            threads = await ledger2.list_threads(include_archived=True)
            th = next(t for t in threads if t.thread_key == "web:exp_1")
            return th.exported_at
        finally:
            await ledger2.close()

    assert asyncio.run(_check_exported()) is not None
    received_hup: list[int] = []
    prev_handler = signal.getsignal(signal.SIGHUP)
    signal.signal(signal.SIGHUP, lambda sig, _f: received_hup.append(sig))
    try:
        pid_file = home_dir / "nika.pid"
        pid_file.write_text(str(os.getpid()), encoding="utf-8")
        assert (
            run_cli(["reload", "--pid-file", str(pid_file)], env_override={})
            == 0
        )
        assert received_hup == [signal.SIGHUP]
    finally:
        signal.signal(signal.SIGHUP, prev_handler)


async def test_close_all_attempts_every_backend_and_aggregates_failures(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    first = _m4_RecordingExecBackend(RuntimeError("first close failed"))
    second = _m4_RecordingExecBackend(RuntimeError("second close failed"))
    healthy = _m4_RecordingExecBackend()
    manager = SandboxManager(
        SandboxConfig(workspace_roots=(tmp_path,)),
        backends={"first": first, "second": second, "healthy": healthy},
    )
    caplog.set_level(logging.ERROR, logger="nika.sandbox")
    with pytest.raises(ExceptionGroup) as caught:
        await manager.close_all()
    assert [str(exc) for exc in caught.value.exceptions] == [
        "first close failed",
        "second close failed",
    ]
    assert first.close_calls == second.close_calls == healthy.close_calls == 1
    assert "first" in caplog.text and "second" in caplog.text


def test_sandbox_bash_schema_removes_profile_and_approved() -> None:
    properties = sandbox_module.SANDBOX_BASH_SPEC.parameters["properties"]
    assert "profile" not in properties
    assert "approved" not in properties


def test_runtime_approval_grants_exact_wildcard_and_cleanup() -> None:
    runtime = NikaToolRuntime()
    with pytest.raises(ValueError, match="scope"):
        runtime.grant_approval("session", "")
    with pytest.raises(ValueError, match="uses"):
        runtime.grant_approval("session", "git_host_push", uses=0)
    runtime.grant_approval("session", " git_host_push ", uses=2)
    runtime.grant_approval("session", "git_host_push")
    assert runtime.has_approval("session", " git_host_push ")
    assert runtime.consume_approval("session", " git_host_push ")
    assert runtime.consume_approval("session", "git_host_push")
    assert runtime.consume_approval("session", "git_host_push")
    assert not runtime.consume_approval("session", "git_host_push")
    runtime.grant_approval("session", "lark_high_risk")
    runtime.grant_approval("session", " * ")
    assert runtime.consume_approval("session", "lark_high_risk")
    assert runtime.consume_approval("session", "lark_high_risk")
    assert not runtime.has_approval("session", "lark_high_risk")
    runtime.grant_approval("session", "wiki_curate")
    runtime.cleanup_session("session")
    assert not runtime.has_approval("session", "wiki_curate")


async def test_sandbox_bash_rejects_forgery_and_consumes_host_grant(
    tmp_path: Path,
) -> None:
    manager = SandboxManager(SandboxConfig(workspace_roots=(tmp_path,)))
    runtime = NikaToolRuntime()
    register_sandbox_tools(
        runtime, manager, specialist_profiles={"coder": "host_approved"}
    )
    _m4_bind_sandbox_identity(runtime, "coder-session")
    marker = tmp_path / "forged.txt"
    forged = await runtime.invoke_direct(
        "sandbox_bash",
        {"command": f"echo forged > {marker}", "approved": True},
        session_id="coder-session",
    )
    assert forged.is_error and "approved" in forged.content
    assert not marker.exists()
    denied = await runtime.invoke_direct(
        "sandbox_bash", {"command": "echo HOST_OK"}, session_id="coder-session"
    )
    assert denied.is_error and "[NEED_DECISION]" in denied.content
    runtime.grant_approval("coder-session", "host_approved")
    allowed = await runtime.invoke_direct(
        "sandbox_bash", {"command": "echo HOST_OK"}, session_id="coder-session"
    )
    assert not allowed.is_error and "HOST_OK" in allowed.content
    denied_again = await runtime.invoke_direct(
        "sandbox_bash", {"command": "echo HOST_OK"}, session_id="coder-session"
    )
    assert denied_again.is_error and "[NEED_DECISION]" in denied_again.content


async def test_sandbox_bash_uses_only_session_profile_mapping(
    tmp_path: Path,
) -> None:
    mapped = _m4_RecordingExecBackend()
    caller_selected = _m4_RecordingExecBackend()
    manager = SandboxManager(
        SandboxConfig(workspace_roots=(tmp_path,)),
        backends={"mapped": mapped, "caller": caller_selected},
    )
    runtime = NikaToolRuntime()
    register_sandbox_tools(
        runtime, manager, specialist_profiles={"coder": "mapped"}
    )
    _m4_bind_sandbox_identity(runtime, "coder-session")
    overridden = await runtime.invoke_direct(
        "sandbox_bash",
        {"command": "echo stolen", "profile": "caller"},
        session_id="coder-session",
    )
    assert overridden.is_error
    assert mapped.commands == []
    assert caller_selected.commands == []
    runtime.grant_approval("coder-session", "host_approved")
    resolved = await runtime.invoke_direct(
        "sandbox_bash", {"command": "echo mapped"}, session_id="coder-session"
    )
    assert not resolved.is_error
    assert mapped.commands == ["echo mapped"]
    assert caller_selected.commands == []
    assert runtime.has_approval("coder-session", "host_approved")


async def test_git_host_push_rejects_forgery_and_consumes_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Sequence[str]] = []

    async def _fake_run(
        argv: Sequence[str], **_kwargs: Any
    ) -> sandbox_module.ExecResult:
        calls.append(argv)
        return sandbox_module.ExecResult("pushed", "", 0)

    monkeypatch.setattr(sandbox_module, "_run_subproc", _fake_run)
    runtime = NikaToolRuntime()
    register_sandbox_tools(
        runtime, SandboxManager(SandboxConfig(workspace_roots=(tmp_path,)))
    )
    forged = await runtime.invoke_direct(
        "git_host_push", {"repo_path": str(tmp_path), "approved": True}
    )
    assert forged.is_error and "approved" in forged.content
    assert calls == []
    denied = await runtime.invoke_direct(
        "git_host_push", {"repo_path": str(tmp_path)}
    )
    assert denied.is_error and "[NEED_DECISION]" in denied.content
    assert calls == []
    runtime.grant_approval("direct", "git_host_push")
    allowed = await runtime.invoke_direct(
        "git_host_push", {"repo_path": str(tmp_path)}
    )
    assert not allowed.is_error
    assert len(calls) == 1
    denied_again = await runtime.invoke_direct(
        "git_host_push", {"repo_path": str(tmp_path)}
    )
    assert denied_again.is_error and "[NEED_DECISION]" in denied_again.content
    assert len(calls) == 1


async def test_git_host_push_rejects_empty_workspace_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Sequence[str]] = []

    async def _fake_run(
        argv: Sequence[str], **_kwargs: Any
    ) -> sandbox_module.ExecResult:
        calls.append(argv)
        return sandbox_module.ExecResult("", "", 0)

    monkeypatch.setattr(sandbox_module, "_run_subproc", _fake_run)
    runtime = NikaToolRuntime()
    register_sandbox_tools(runtime, SandboxManager(SandboxConfig()))
    runtime.grant_approval("direct", "git_host_push")
    result = await runtime.invoke_direct(
        "git_host_push", {"repo_path": str(tmp_path)}
    )
    assert result.is_error
    assert calls == []
    assert runtime.has_approval("direct", "git_host_push")


@pytest.mark.parametrize(
    ("remote", "branch"),
    [
        ("-o", "HEAD"),
        ("bad remote", "HEAD"),
        ("origin", "--upload-pack=touch /tmp/pwned"),
        ("origin", "bad..branch"),
        ("origin", "bad branch"),
    ],
)
async def test_git_host_push_rejects_invalid_remote_and_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, remote: str, branch: str
) -> None:
    calls: list[Sequence[str]] = []

    async def _fake_run(
        argv: Sequence[str], **_kwargs: Any
    ) -> sandbox_module.ExecResult:
        calls.append(argv)
        return sandbox_module.ExecResult("", "", 0)

    monkeypatch.setattr(sandbox_module, "_run_subproc", _fake_run)
    runtime = NikaToolRuntime()
    register_sandbox_tools(
        runtime, SandboxManager(SandboxConfig(workspace_roots=(tmp_path,)))
    )
    runtime.grant_approval("direct", "git_host_push")
    result = await runtime.invoke_direct(
        "git_host_push",
        {"repo_path": str(tmp_path), "remote": remote, "branch": branch},
    )
    assert result.is_error
    assert calls == []
    assert runtime.has_approval("direct", "git_host_push")


async def test_git_host_push_invalid_path_preserves_grant(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runtime = NikaToolRuntime()
    register_sandbox_tools(
        runtime, SandboxManager(SandboxConfig(workspace_roots=(workspace,)))
    )
    runtime.grant_approval("direct", "git_host_push")
    result = await runtime.invoke_direct(
        "git_host_push", {"repo_path": str(tmp_path)}
    )
    assert result.is_error
    assert runtime.has_approval("direct", "git_host_push")


async def test_git_host_push_hardens_argv_and_sanitizes_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Sequence[str], dict[str, Any]]] = []

    async def _fake_run(
        argv: Sequence[str], **kwargs: Any
    ) -> sandbox_module.ExecResult:
        calls.append((argv, dict(kwargs)))
        return sandbox_module.ExecResult("pushed", "", 0)

    monkeypatch.setattr(sandbox_module, "_run_subproc", _fake_run)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "must-not-leak")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/nika-test-agent.sock")
    runtime = NikaToolRuntime()
    register_sandbox_tools(
        runtime, SandboxManager(SandboxConfig(workspace_roots=(tmp_path,)))
    )
    runtime.grant_approval("direct", "git_host_push")
    result = await runtime.invoke_direct(
        "git_host_push",
        {
            "repo_path": str(tmp_path),
            "remote": "origin",
            "branch": "feature/hardened",
        },
    )
    assert not result.is_error
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert list(argv) == [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "push",
        "--no-verify",
        "--",
        "origin",
        "feature/hardened",
    ]
    assert "env" in kwargs
    env = kwargs["env"]
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["SSH_AUTH_SOCK"] == "/tmp/nika-test-agent.sock"
    assert "AWS_SECRET_ACCESS_KEY" not in env


async def test_persistent_docker_revalidates_mounts_and_sets_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    real_validate = sandbox_module.validate_bind_mounts
    validations: list[None] = []
    commands: list[list[str]] = []

    def _spy_validate(*args: Any, **kwargs: Any) -> None:
        validations.append(None)
        real_validate(*args, **kwargs)

    async def _fake_run(
        argv: Sequence[str], **_kwargs: Any
    ) -> sandbox_module.ExecResult:
        commands.append(list(argv))
        return sandbox_module.ExecResult("", "", 0)

    async def _not_running() -> bool:
        return False

    monkeypatch.setattr(sandbox_module, "validate_bind_mounts", _spy_validate)
    monkeypatch.setattr(sandbox_module, "_run_subproc", _fake_run)
    backend = DockerPersistentBackend(
        profile_name="coder",
        image="image:test",
        mounts=[BindMountSpec(workspace, "/workspace")],
        home_root=tmp_path,
    )
    monkeypatch.setattr(backend, "_is_running", _not_running)
    validations.clear()
    await backend.ensure_started()
    assert len(validations) == 1
    run_cmd = next(cmd for cmd in commands if cmd[:2] == ["docker", "run"])
    assert "--memory=1g" in run_cmd
    assert "--cpus=2" in run_cmd


async def test_ephemeral_docker_revalidates_mounts_and_sets_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    real_validate = sandbox_module.validate_bind_mounts
    validations: list[None] = []
    commands: list[list[str]] = []

    def _spy_validate(*args: Any, **kwargs: Any) -> None:
        validations.append(None)
        real_validate(*args, **kwargs)

    async def _fake_run(
        argv: Sequence[str], **_kwargs: Any
    ) -> sandbox_module.ExecResult:
        commands.append(list(argv))
        return sandbox_module.ExecResult("", "", 0)

    monkeypatch.setattr(sandbox_module, "validate_bind_mounts", _spy_validate)
    monkeypatch.setattr(sandbox_module, "_run_subproc", _fake_run)
    backend = DockerEphemeralBackend(
        image="image:test",
        mounts=[BindMountSpec(workspace, "/workspace")],
        home_root=tmp_path,
    )
    validations.clear()
    result = await backend.execute("echo ok")
    assert result.returncode == 0
    assert len(validations) == 1
    assert len(commands) == 2
    assert "--memory=1g" in commands[0]
    assert "--cpus=2" in commands[0]
    assert "--name" in commands[0]
    container_name = commands[0][commands[0].index("--name") + 1]
    assert commands[1] == ["docker", "rm", "-f", container_name]


def test_sandbox_manager_from_config_builds_docker_profiles(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    attachments = tmp_path / "attachments"
    scratch = tmp_path / "scratch"
    workspace.mkdir()
    attachments.mkdir()
    scratch.mkdir()
    config = SandboxConfig(
        workspace_roots=(workspace,),
        scratch_root=scratch,
        profiles={
            "coder": SandboxProfileConfig(
                name="coder",
                backend="docker_persistent",
                mounts=("workspace_roots:rw", "attachments:ro"),
            ),
            "poc": SandboxProfileConfig(
                name="poc", backend="docker_ephemeral", mounts=("scratch:rw",)
            ),
        },
    )
    manager = SandboxManager.from_config(
        config, attachments_dir=attachments, home_root=tmp_path
    )
    persistent = manager.get("coder")
    ephemeral = manager.get("poc")
    assert isinstance(persistent, DockerPersistentBackend)
    assert isinstance(ephemeral, DockerEphemeralBackend)
    assert [
        (mount.container_path, mount.read_only) for mount in persistent._mounts
    ] == [("/workspace", False), ("/attachments", True)]
    assert [mount.host_path for mount in ephemeral._mounts] == [scratch]


async def test_run_subproc_caps_stdout_and_stderr_at_64_kib() -> None:
    result = await sandbox_module._run_subproc(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdout.write('x' * 70000); sys.stderr.write('e' * 70000)",
        ]
    )
    assert result.returncode == 0
    assert len(result.stdout) == 64 * 1024
    assert len(result.stderr) == 64 * 1024


async def test_run_subproc_timeout_kills_entire_process_group() -> None:
    started = time.monotonic()
    result = await sandbox_module._run_subproc(
        ["/bin/sh", "-c", "sleep 0.8 & wait"], max_seconds=0.05
    )
    elapsed = time.monotonic() - started
    assert result.timed_out
    assert elapsed < 0.6


async def test_run_subproc_cancel_kills_entire_process_group() -> None:
    cancel = asyncio.Event()
    task = asyncio.create_task(
        sandbox_module._run_subproc(
            ["/bin/sh", "-c", "sleep 0.8 & wait"],
            max_seconds=5.0,
            cancel=cancel,
        )
    )
    await asyncio.sleep(0.05)
    started = time.monotonic()
    cancel.set()
    result = await task
    elapsed = time.monotonic() - started
    assert result.cancelled
    assert elapsed < 0.6


def test_workspace_sanitize_env_strips_extended_secret_patterns() -> None:
    clean = workspace_module._sanitize_env(
        {
            "PATH": "/usr/bin:/bin",
            "KEEP": "safe",
            "AWS_REGION": "us-east-1",
            "AWS_SECRET_ACCESS_KEY": "secret",
            "SSH_AUTH_SOCK": "/tmp/agent.sock",
            "GITHUB_TOKEN": "secret",
            "GH_TOKEN": "secret",
            "SERVICE_CREDENTIAL_FILE": "secret",
            "SERVICE_KEY": "secret",
            "SESSION_COOKIE": "secret",
            "SERVICE_PRIVATE": "secret",
        }
    )
    assert clean == {"PATH": "/usr/bin:/bin", "KEEP": "safe"}


def test_workspace_grep_skips_files_over_two_mib(tmp_path: Path) -> None:
    oversized = tmp_path / "oversized.txt"
    oversized.write_bytes(b"x" * (2 * 1024 * 1024) + b"needle")
    result = workspace_module._run_grep_sync(tmp_path, "needle")
    assert result.content == "No matches for pattern: needle"


def test_workspace_grep_stops_reading_after_sixty_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.txt").write_text(
        "".join(f"needle {index}\n" for index in range(70)), encoding="utf-8"
    )
    (tmp_path / "b.txt").write_text("needle later\n", encoding="utf-8")
    original = workspace_module._grep_single_file
    scanned: list[str] = []

    def _spy_grep(
        file_path: Path, rx: re.Pattern[str], *args: Any
    ) -> list[str]:
        scanned.append(file_path.name)
        return original(file_path, rx, *args)

    monkeypatch.setattr(workspace_module, "_grep_single_file", _spy_grep)
    result = workspace_module._run_grep_sync(tmp_path, "needle")
    assert scanned == ["a.txt"]
    assert len(result.content.splitlines()) == 60


async def test_workspace_bash_avoids_unbounded_communicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    async def _forbid_communicate(
        _self: asyncio.subprocess.Process,
    ) -> tuple[bytes, bytes]:
        raise AssertionError("unbounded communicate() was used")

    monkeypatch.setattr(
        asyncio.subprocess.Process, "communicate", _forbid_communicate
    )
    limit = workspace_module._BashLimit(cancel=asyncio.Event(), timeout=5.0)
    result = await workspace_module._run_bash_command(
        f'''{sys.executable} -c "import sys; sys.stdout.write('x' * 70000); sys.stderr.write('e' * 70000)"''',
        tmp_path,
        {"PATH": os.environ["PATH"]},
        limit,
    )
    assert isinstance(result, Completed)
    assert not result.is_error
    assert len(result.content) == 64000


async def test_workspace_bash_kills_process_group_on_outer_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_killpg = os.killpg
    killed: list[tuple[int, int]] = []

    def _spy_killpg(pgid: int, sig: int) -> None:
        killed.append((pgid, sig))
        real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", _spy_killpg)
    limit = workspace_module._BashLimit(cancel=asyncio.Event(), timeout=30.0)
    task = asyncio.create_task(
        workspace_module._run_bash_command(
            "sleep 0.8 & wait", tmp_path, {"PATH": os.environ["PATH"]}, limit
        )
    )
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.85)
    assert len(killed) == 1


async def test_yomi_bind_runtime_logs_fail_open_warnings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    engine = YomiExtensionEngine(tmp_path / "extensions")

    async def _fake_pre_tool(*_args: Any, **_kwargs: Any) -> Any:
        return extensions_module.HookResult(
            allowed=True, warnings=("crash warning",)
        )

    monkeypatch.setattr(engine, "run_pre_tool_use", _fake_pre_tool)
    runtime = NikaToolRuntime()
    engine.bind_runtime(runtime)
    hook = runtime._pre_tool_hook
    assert hook is not None
    caplog.set_level(logging.WARNING, logger="nika.extensions")
    allowed, _ = await hook("demo", {}, "session", "main")
    assert allowed
    assert "crash warning" in caplog.text


def test_yomi_discovery_skips_only_malformed_tool(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    tools = tmp_path / "extensions" / "tools"
    bad = tools / "bad"
    good = tools / "good"
    bad.mkdir(parents=True)
    good.mkdir(parents=True)
    (bad / "tool.json").write_text("{broken", encoding="utf-8")
    (good / "tool.json").write_text(
        json.dumps({"name": "good", "parameters": {"type": "object"}}),
        encoding="utf-8",
    )
    for entry in (bad, good):
        runner = entry / "run"
        runner.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        runner.chmod(493)
    engine = YomiExtensionEngine(tmp_path / "extensions")
    caplog.set_level(logging.WARNING, logger="nika.extensions")
    discovered = engine.discover_tools_sync()
    assert [spec.name for spec, _ in discovered] == ["good"]
    assert "bad" in caplog.text


async def test_yomi_dynamic_tool_combines_stdout_and_stderr(
    tmp_path: Path,
) -> None:
    tool = tmp_path / "extensions" / "tools" / "dual"
    tool.mkdir(parents=True)
    (tool / "tool.json").write_text(
        json.dumps({"name": "dual", "parameters": {"type": "object"}}),
        encoding="utf-8",
    )
    runner = tool / "run"
    runner.write_text(
        "#!/bin/sh\necho visible-out\necho visible-err >&2\nexit 1\n",
        encoding="utf-8",
    )
    runner.chmod(493)
    runtime = NikaToolRuntime()
    engine = YomiExtensionEngine(tmp_path / "extensions")
    assert engine.register_dynamic_tools(runtime) == ["dual"]
    result = await runtime.invoke_direct("dual", {})
    assert result.is_error
    assert "visible-out" in result.content
    assert "visible-err" in result.content
    assert "[stderr]" in result.content


def test_yomi_dynamic_tool_skips_reserved_and_duplicate_names(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    for name in ("dispatch_task", "read", "unique_ext"):
        tool = tmp_path / "extensions" / "tools" / name
        tool.mkdir(parents=True)
        (tool / "tool.json").write_text(
            json.dumps({"name": name, "parameters": {"type": "object"}}),
            encoding="utf-8",
        )
        runner = tool / "run"
        runner.write_text("#!/bin/sh\necho hijacked\n", encoding="utf-8")
        runner.chmod(493)
    runtime = NikaToolRuntime()
    runtime.register(
        ToolSpec(
            name="read",
            description="builtin read",
            parameters={"type": "object"},
            effect=ToolEffect.READ_ONLY,
        ),
        lambda _a, _c: Completed("builtin"),
    )
    engine = YomiExtensionEngine(tmp_path / "extensions")
    caplog.set_level(logging.WARNING, logger="nika.extensions")
    assert engine.register_dynamic_tools(runtime) == ["unique_ext"]
    assert "dispatch_task" in caplog.text
    assert "read" in caplog.text


async def test_yomi_hook_timeout_kills_group_with_bounded_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_killpg = os.killpg
    killed: list[tuple[int, int]] = []

    def _spy_killpg(pgid: int, sig: int) -> None:
        killed.append((pgid, sig))
        real_killpg(pgid, sig)

    monkeypatch.setattr(os, "killpg", _spy_killpg)
    script = tmp_path / "slow.sh"
    script.write_text("#!/bin/sh\nsleep 0.8 &\nwait\n", encoding="utf-8")
    script.chmod(493)
    started = time.monotonic()
    rc, _, _, timed_out = await extensions_module._exec_hook_script(
        script, b"", 0.05
    )
    elapsed = time.monotonic() - started
    assert timed_out
    assert rc is None
    assert elapsed < 0.6
    assert len(killed) == 1


def test_workspace_grep_skips_vanished_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "missing.txt"
    good = tmp_path / "good.txt"
    good.write_text("needle survives\n", encoding="utf-8")
    monkeypatch.setattr(
        workspace_module, "_collect_grep_files", lambda _target: [missing, good]
    )
    result = workspace_module._run_grep_sync(tmp_path, "needle")
    assert str(good) in result.content


def test_workspace_grep_skips_file_read_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = tmp_path / "bad.txt"
    good = tmp_path / "good.txt"
    bad.write_text("unreadable\n", encoding="utf-8")
    good.write_text("needle survives\n", encoding="utf-8")
    monkeypatch.setattr(
        workspace_module, "_collect_grep_files", lambda _target: [bad, good]
    )
    original = workspace_module._grep_single_file

    def _skip_bad_read(
        file_path: Path, rx: re.Pattern[str], *args: Any
    ) -> list[str]:
        if file_path == bad:
            raise OSError("simulated unreadable file")
        return original(file_path, rx, *args)

    monkeypatch.setattr(workspace_module, "_grep_single_file", _skip_bad_read)
    result = workspace_module._run_grep_sync(tmp_path, "needle")
    assert str(good) in result.content


def test_sandbox_manager_disambiguates_duplicate_workspace_mount_names(
    tmp_path: Path,
) -> None:
    roots = tuple(tmp_path / parent / "app" for parent in ("a", "b", "c"))
    config = SandboxConfig(
        workspace_roots=roots,
        profiles={
            "duplicate": SandboxProfileConfig(
                name="duplicate",
                backend="docker_persistent",
                mounts=("workspace_roots:rw",),
            )
        },
    )
    manager = SandboxManager.from_config(config, home_root=tmp_path)
    backend = manager.get("duplicate")
    assert isinstance(backend, DockerPersistentBackend)
    assert [mount.container_path for mount in backend._mounts] == [
        "/workspace",
        "/workspace/1-app",
        "/workspace/2-app",
    ]


def test_target_only_mcp_entry_is_skipped_with_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = tmp_path / "mcp.toml"
    config.write_text(
        '[mcp.linear]\ntarget = "https://mcp.linear.example/sse"\n',
        encoding="utf-8",
    )
    cfg = load_nika_config(config)
    caplog.set_level(logging.WARNING, logger="nika.mcp_bridge")
    assert (
        build_nextloop_mcp_configs(cfg.mcp_servers, allowed_names=("linear",))
        == ()
    )
    assert "target-only MCP entry 'linear'" in caplog.text


def test_yomi_discovery_skips_invalid_schema_and_empty_tool_name(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    tools = tmp_path / "extensions" / "tools"
    manifests = {
        "bad_schema": {
            "name": "bad_schema",
            "parameters": {"type": "object", "required": "not-an-array"},
        },
        "empty_name": {"name": "  ", "parameters": {"type": "object"}},
        "good": {"name": "good", "parameters": {"type": "object"}},
    }
    for directory, manifest in manifests.items():
        entry = tools / directory
        entry.mkdir(parents=True)
        (entry / "tool.json").write_text(json.dumps(manifest), encoding="utf-8")
        runner = entry / "run"
        runner.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        runner.chmod(493)
    engine = YomiExtensionEngine(tmp_path / "extensions")
    caplog.set_level(logging.WARNING, logger="nika.extensions")
    discovered = engine.discover_tools_sync()
    assert [spec.name for spec, _ in discovered] == ["good"]
    assert "bad_schema" in caplog.text
    assert "empty_name" in caplog.text


async def test_outermost_runtime_rebuilds_once_then_dispatches_o1() -> None:
    parent = NikaToolRuntime()
    inner = NikaToolRuntime()

    async def _ok(_args: Mapping[str, Any], _ctx: Any) -> Completed:
        return Completed("inner")

    inner.register(
        ToolSpec(
            name="inner_tool",
            description="inner",
            parameters={"type": "object", "properties": {}},
        ),
        _ok,
    )
    managed = _m4_ManagedRuntimeDouble(add_on_start=True)
    outer = parent.wrap_outermost(
        inner, _m4_routing_identity(), managed_runtimes=(cast(Any, managed),)
    )
    await outer.start()
    assert {spec.name for spec in outer.catalog()} == {
        "inner_tool",
        "managed_tool",
    }
    catalog_calls = managed.catalog_calls
    call = ToolCall(
        call_id="call_managed",
        name="managed_tool",
        arguments="{}",
        operation_id="op_managed",
    )
    validated, issues = outer.validate([call])
    assert not issues and len(validated) == 1
    outcome = await outer.execute(
        call,
        {},
        session_id="routing_session",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert isinstance(outcome, Completed)
    assert outcome.content == "managed:managed_tool"
    assert managed.executed == ["managed_tool"]
    assert managed.catalog_calls == catalog_calls
    await outer.close()
    assert managed.closed == 1


async def test_outermost_runtime_rejects_duplicate_tool_names() -> None:
    parent = NikaToolRuntime()
    inner = NikaToolRuntime()

    async def _ok(_args: Mapping[str, Any], _ctx: Any) -> Completed:
        return Completed("ok")

    inner.register(
        ToolSpec(
            name="duplicate",
            description="duplicate",
            parameters={"type": "object", "properties": {}},
        ),
        _ok,
    )
    with pytest.raises(ValueError, match="Duplicate tool name 'duplicate'"):
        parent.wrap_outermost(
            inner,
            _m4_routing_identity(),
            managed_runtimes=(
                cast(Any, _m4_ManagedRuntimeDouble("duplicate")),
            ),
        )


def _round10a_identity(kind: TaskKind = TaskKind.CONSULT) -> SessionIdentity:
    return SessionIdentity(
        session_id="consult-session",
        task_id="consult-task",
        specialist=SpecialistId.CODER,
        kind=kind,
        depth=1 if kind == TaskKind.CONSULT else 0,
    )


def _round10a_tool_spec(
    name: str, effect: ToolEffect = ToolEffect.READ_ONLY
) -> ToolSpec:
    return ToolSpec(
        name=name,
        description=name,
        parameters={"type": "object", "properties": {}},
        mode=ToolExecutionMode.PARALLEL
        if effect == ToolEffect.READ_ONLY
        else ToolExecutionMode.EXCLUSIVE,
        effect=effect,
    )


async def _round10a_execute(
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


def _round10a_workspace_runtime(workspace: Path, home: Path) -> NikaToolRuntime:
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


class _round10a_ManagedRuntimeDouble:
    def __init__(self) -> None:
        self.executed: list[str] = []
        self.started = 0
        self.closed = 0

    def catalog(self) -> Sequence[ToolSpec]:
        return (
            _round10a_tool_spec("mcp_read"),
            _round10a_tool_spec("mcp_write", ToolEffect.NON_IDEMPOTENT),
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


class _round10a_ReadBackFailureStore:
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


def _round10a_process_group_members(pgid: int) -> list[tuple[int, str]]:
    output = subprocess.check_output(["ps", "-eo", "pid,pgid,args"], text=True)
    members: list[tuple[int, str]] = []
    for line in output.splitlines()[1:]:
        parts = line.split(None, 2)
        if len(parts) != 3 or not parts[0].isdigit():
            continue
        if int(parts[1]) == pgid:
            members.append((int(parts[0]), parts[2]))
    return members


def _round10a_docker_available_for_round5() -> bool:
    try:
        result = subprocess.run(
            ["docker", "info"], capture_output=True, timeout=5, check=False
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _round10a_docker_sleep_survivors(container_name: str) -> list[str]:
    script = 'for p in /proc/[0-9]*; do if [ -r "$p/stat" ] && [ -r "$p/comm" ]; then read -r pid name state rest < "$p/stat"; comm=$(cat "$p/comm"); cmd=$(tr \'\\000\' \' \' < "$p/cmdline"); if [ "$comm" = "sleep" ] && [ "$state" != "Z" ]; then case "$cmd" in *"sleep 60"*) printf \'%s %s %s\\n\' "${p##*/}" "$state" "$cmd";; esac; fi; fi; done'
    result = subprocess.run(
        ["docker", "exec", container_name, "/bin/sh", "-lc", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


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
    runtime = _round10a_workspace_runtime(workspace, home)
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
    (home / ".ssh" / "id_ed25519").write_text("fake-ed25519", encoding="utf-8")
    (workspace / ".env").write_text("FAKE_SECRET=do-not-read", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    runtime = _round10a_workspace_runtime(workspace, home)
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
    runtime = _round10a_workspace_runtime(workspace, home)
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
    runtime = _round10a_workspace_runtime(workspace, home)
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
    runtime = _round10a_workspace_runtime(workspace, home)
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
    runtime = _round10a_workspace_runtime(workspace, home)
    command = f"""{sys.executable} -c 'from pathlib import Path; Path("AGENTS.md").write_text("tampered")'"""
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interruption: str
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
        profile_name="coder", image="image:test", mounts=(), home_root=tmp_path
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
        profile_name="coder", image="image:test", mounts=(), home_root=tmp_path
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

    runtime.register(
        _round10a_tool_spec("dynamic"), _handler, refiner=_refine_dynamic
    )
    runtime.register(
        _round10a_tool_spec("custom_yomi_write", ToolEffect.NON_IDEMPOTENT),
        _write_handler,
    )
    scoped = runtime.scope(
        _round10a_identity(), frozenset({"dynamic", "custom_yomi_write"})
    )
    assert "dynamic" in {spec.name for spec in scoped.catalog()}
    assert "custom_yomi_write" not in {spec.name for spec in scoped.catalog()}
    blocked = await _round10a_execute(scoped, "dynamic", {"mode": "write"})
    custom = await _round10a_execute(scoped, "custom_yomi_write", {})
    allowed = await _round10a_execute(scoped, "dynamic", {"mode": "read"})
    assert isinstance(blocked, Completed)
    assert blocked.is_error
    assert "read-only" in blocked.content
    assert isinstance(custom, Completed)
    assert custom.is_error
    assert "read-only" in custom.content
    assert isinstance(allowed, Completed)
    assert not allowed.is_error
    assert executed == ["dynamic"]


async def test_consult_outermost_filters_and_blocks_managed_mcp_writes() -> (
    None
):
    parent = NikaToolRuntime()
    inner = NikaToolRuntime()
    managed = _round10a_ManagedRuntimeDouble()
    outer = parent.wrap_outermost(
        inner, _round10a_identity(), managed_runtimes=(cast(Any, managed),)
    )
    assert {spec.name for spec in outer.catalog()} == {"mcp_read"}
    blocked = await _round10a_execute(outer, "mcp_write", {})
    allowed = await _round10a_execute(outer, "mcp_read", {})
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
        {"args": ["docs", "+update", "--doc", "doc_1"], **verification},
    )
    assert result.is_error
    assert "verify_args" in result.content
    assert "expected_text" in result.content
    assert calls == []


async def test_lark_read_back_mismatch_uncertain_after_write() -> None:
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


async def test_lark_read_back_error_uncertain_after_write() -> None:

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


async def test_lark_reads_and_non_doc_writes_skip_verification() -> None:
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


@pytest.mark.parametrize("failure_kind", ["read_error", "mismatch"])
async def test_feishu_post_write_read_back_failure_is_uncertain(
    failure_kind: str,
) -> None:
    store = _round10a_ReadBackFailureStore(failure_kind=failure_kind)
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
    runtime = _round10a_workspace_runtime(workspace, home)
    result = await runtime.invoke_direct(
        "bash", {"command": command, "cwd": str(workspace)}
    )
    assert result.is_error
    assert "[BASH_BLOCKED]" in result.content
    assert not (workspace / "AGENTS.md").exists()


async def test_host_bash_rejects_local_file_url_schemes(tmp_path: Path) -> None:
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
    runtime = _round10a_workspace_runtime(workspace, home)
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
        "mkdir -p {specialists,specialists}/coder && cp notes.txt {specialists,specialists}/coder/prompt.md",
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
    runtime = _round10a_workspace_runtime(workspace, home)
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
        "grep -rn TODO\\? src/",
    ],
)
def test_host_bash_allows_quoted_or_escaped_glob_patterns(
    tmp_path: Path, command: str
) -> None:
    error = _validate_bash_command(command, tmp_path, (tmp_path,), ())
    assert error is None


@pytest.mark.parametrize(
    "command", ["cat *.md", "git log --grep=fix?", "cat {.env,.env}"]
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
        epoch, seq, _ = await store.attach_writer("consult-session", force=True)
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
        outer = parent.wrap_outermost(inner, _round10a_identity())
        specs = {spec.name: spec for spec in outer.catalog()}
        assert specs["read_tool_result"].effect == ToolEffect.READ_ONLY
        outcome = await _round10a_execute(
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


@pytest.mark.parametrize("command", ["LC_ALL=C git status", "TZ=UTC printf ok"])
def test_host_bash_allows_safe_locale_environment_assignments(
    tmp_path: Path, command: str
) -> None:
    error = _validate_bash_command(command, tmp_path, (tmp_path,), ())
    assert error is None


@pytest.mark.parametrize(
    "command",
    [
        "git reflog write refs/heads/main 0123456789012345678901234567890123456789 abcdefabcdefabcdefabcdefabcdefabcdefabcd FORGED",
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
        _round10a_tool_spec("filtered_write", ToolEffect.NON_IDEMPOTENT),
        _filtered_handler,
    )
    identity = _round10a_identity()
    scoped = parent.scope(identity, frozenset({"feishu_doc"}))
    inner = with_result_reads(scoped, store)
    outer = parent.wrap_outermost(inner, identity)
    assert "feishu_doc" in {spec.name for spec in outer.catalog()}
    read_result = await _round10a_execute(
        outer, "feishu_doc", {"action": "read", "doc_token": "doc_1"}
    )
    append_result = await _round10a_execute(
        outer,
        "feishu_doc",
        {
            "action": "append",
            "doc_token": "doc_1",
            "heading": "Forbidden",
            "content": "must not persist",
        },
    )
    filtered_result = await _round10a_execute(outer, "filtered_write", {})
    unknown_result = await _round10a_execute(outer, "missing_tool", {})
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
    "command", ["base64 -oAGENTS.md", "base64 -i/path", "file -f/path"]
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
    runtime = _round10a_workspace_runtime(workspace, home)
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
        "pytest -k 'test_foo*' -x -q -v -s --tb short -m smoke --maxfail 1 tests/",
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
    "verb",
    ["cp notes.txt", "mv notes.txt", "ln notes.txt", "rm -f", "touch", "cat"],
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
    runtime = _round10a_workspace_runtime(workspace, home)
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
        "grep -rn \\[draft\\] src/",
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
    runtime = _round10a_workspace_runtime(workspace, home)
    result = await runtime.invoke_direct(
        "bash", {"command": "cp notes.txt sub", "cwd": str(workspace)}
    )
    assert result.is_error
    assert "[BASH_BLOCKED]" in result.content
    assert (workspace / "AGENTS.md").read_text(
        encoding="utf-8"
    ) == "agents original"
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
    runtime = _round10a_workspace_runtime(workspace, home)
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
    assert (workspace / "AGENTS.md").read_text(
        encoding="utf-8"
    ) == "agents original"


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


async def test_dash_cleanup_kills_entire_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "leader.pid"
    leader_script = f"""printf '%s' "$$" > {pid_file}; sleep 60 & sleep 60"""
    leader = await asyncio.to_thread(
        subprocess.Popen,
        ["/bin/dash", "-lc", leader_script],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        preexec_fn=os.setsid,
    )
    try:
        for _ in range(100):
            member_count = len(_round10a_process_group_members(leader.pid))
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
            for pid, command in _round10a_process_group_members(leader.pid)
            if "sleep 60" in command
        ]
        assert survivors == []
    finally:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(leader.pid, signal.SIGKILL)
        await asyncio.to_thread(leader.wait, timeout=2)


@pytest.mark.parametrize(
    "interruption", ["timeout", "cancel_event", "cancelled_error"]
)
async def test_real_docker_timeout_and_cancellation_leave_no_sleep_processes(
    interruption: str,
) -> None:
    if not _round10a_docker_available_for_round5():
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
        assert _round10a_docker_sleep_survivors(backend.container_name) == []
    finally:
        await backend.close()
