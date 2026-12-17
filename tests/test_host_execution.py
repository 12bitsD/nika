"""Host execution and runtime regression scenarios."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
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
    with_result_reads,
)

from nika.cli import run_cli
from nika.config import DeviceLinkConfig, load_nika_config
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
from nika.core.tools import NikaToolRuntime, OutermostToolRuntime
from nika.daemon.assembly import ALL_DECLARED_TOOLS
from nika.im import lark_tools as lark_tools_module
from nika.im.feishu import RecordedFeishuTransport
from nika.im.feishu_doc import (
    _DocEdit,
    _mutate_doc_locked,
    register_feishu_doc_tools,
)
from nika.im.lark_tools import CliResult, register_lark_cli_tools
from nika.memory.memory_prefix import FrozenPrefixAssembler
from nika.proc import BoundedProcessResult, run_bounded_process
from nika.runtime.delivery import SchedulerDeps
from nika.runtime.scheduler import NikaScheduler
from nika.runtime.sessions import register_session_tools
from nika.skills import packs as packs_module
from nika.skills.mcp_bridge import build_nextloop_mcp_configs
from nika.skills.packs import SpecialistPack, load_specialist_packs
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.workspace import extensions as extensions_module
from nika.workspace import host_git as host_git_module
from nika.workspace import workspace as workspace_module
from nika.workspace.device_link import (
    DeviceLinkRunner,
    register_device_link_tools,
    register_device_transfer_tools,
)
from nika.workspace.extensions import FilesystemExtensionEngine
from nika.workspace.host_git import register_host_git_tools
from nika.workspace.workspace import WorkspaceMount, register_workspace_tools
from tests.support import REPO_ROOT, InMemoryFeishuDocStore, assert_process_died


async def _read_background_pid(pid_file: Path) -> int:
    for _ in range(200):
        try:
            raw_pid = await asyncio.to_thread(
                pid_file.read_text, encoding="utf-8"
            )
            return int(raw_pid.strip())
        except (FileNotFoundError, ValueError):
            await asyncio.sleep(0.01)
    raise AssertionError(f"Background child PID was not written: {pid_file}")


async def _assert_process_died(pid: int) -> None:
    await assert_process_died(pid)


class _PrefixCapturingProvider:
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


class _ApprovalFlowProvider:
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
    provider = _ApprovalFlowProvider(provider_gate)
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
        paused = await ledger.get_active_task("web:approve")
        assert paused is not None
        approved = await sched.apply_control(approve_action)
        assert approved["ok"] is True
        await asyncio.wait_for(provider.started.wait(), timeout=1.0)
        assert runtime.has_approval(approved_sid, "lark_high_risk")
        replayed = await sched.apply_control(
            ControlAction(
                action=ControlActionKind.DECIDE,
                thread_key="web:approve",
                source="web",
                decision="approve",
                text="proceed",
                approval_id=paused.task_id,
            )
        )
        assert replayed == {"ok": False, "action": "decide"}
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
    provider = _PrefixCapturingProvider()
    runtime = NikaToolRuntime()
    register_lark_cli_tools(runtime)
    packs = load_specialist_packs(
        REPO_ROOT / "specialists",
        available_tools=ALL_DECLARED_TOOLS,
    )
    eval_tools = packs[SpecialistId.EVAL].tools
    assert not eval_tools & {"write", "edit", "lark_full"}
    assert "bash" in eval_tools
    main_tools = packs[SpecialistId.MAIN].tools
    assert not main_tools & {"write", "edit", "lark_full"}
    assert "bash" in main_tools
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=provider,
            runtime=runtime,
            packs=packs,
            feishu_transport=RecordedFeishuTransport(),
            memory_dir=mem,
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
        main_agents = (
            (REPO_ROOT / "specialists" / "main" / "AGENTS.md")
            .read_text(encoding="utf-8")
            .strip()
        )
        main_pack_sp = packs[SpecialistId.MAIN].loop_config.system_prompt
        assert main_pack_sp and "{{" not in main_pack_sp
        assert provider.system_texts[0].startswith(main_pack_sp)
        assert "Main Role v1" not in provider.system_texts[0]
        assert "# Memory v1" in provider.system_texts[0]
        assert (
            "[RuntimeContext: role=main | source=web]" in provider.user_texts[0]
        )
        unchanged_sys = sched._prefixes.assemble(
            session_id=dec.task.session_id,
            base_system_prompt="fallback",
        )
        assert (
            hashlib.sha256(unchanged_sys.encode("utf-8")).hexdigest()
            == provider.system_hashes[0]
        )
        (mem / "MEMORY.md").write_text(
            "# Memory v2\n- updated\n", encoding="utf-8"
        )
        (mem / "roles" / "main.md").write_text(
            "# Main Role v2\n", encoding="utf-8"
        )
        refreshed_sys = sched._prefixes.assemble(
            session_id=dec.task.session_id,
            base_system_prompt="fallback",
        )
        # V2: unchanged memory keeps byte-identical prefix; edited MEMORY.md
        # refreshes on the next turn while legacy roles/ remains ignored.
        assert "# Memory v2" in refreshed_sys
        assert "Main Role v2" not in refreshed_sys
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
        assert "# Memory v2" in provider.system_texts[1]
        assert "Main Role v2" not in provider.system_texts[1]
        assert main_agents in provider.system_texts[1]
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
        child_pid = await _read_background_pid(pid_file)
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
    await _assert_process_died(child_pid)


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
        child_pid = await _read_background_pid(pid_file)
        with pytest.raises(TimeoutError):
            await runner
    finally:
        if not runner.done():
            runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
    assert sessions == [True]
    assert len(killed) == 1
    await _assert_process_died(child_pid)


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
        child_pid = await _read_background_pid(pid_file)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert sessions == [True]
    assert len(killed) == 1
    await _assert_process_died(child_pid)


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


def test_frozen_prefix_ignores_legacy_roles_directory(tmp_path: Path) -> None:
    memory_dir = tmp_path / "memory"
    (memory_dir / "roles").mkdir(parents=True)
    (memory_dir / "roles" / "main.md").write_text(
        "LEGACY_ROLE_SECRET\n", encoding="utf-8"
    )
    (memory_dir / "MEMORY.md").write_text("safe memory\n", encoding="utf-8")
    frozen = FrozenPrefixAssembler(memory_dir).assemble(
        session_id="legacy-roles",
        base_system_prompt="BASE_PROMPT",
    )
    assert frozen == "BASE_PROMPT\n\nsafe memory"


def test_frozen_prefix_rejects_memory_symlink(tmp_path: Path) -> None:
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir(parents=True)
    outside = tmp_path / "outside-memory.md"
    outside.write_text("MEMORY_SECRET\n", encoding="utf-8")
    (memory_dir / "MEMORY.md").symlink_to(outside)
    frozen = FrozenPrefixAssembler(memory_dir).assemble(
        session_id="memory-symlink",
        base_system_prompt="BASE_PROMPT",
    )
    assert frozen == "BASE_PROMPT"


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


def test_frozen_prefix_handles_memory_symlink_loop(tmp_path: Path) -> None:
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir(parents=True)
    (memory_dir / "MEMORY.md").symlink_to("MEMORY.md")
    frozen = FrozenPrefixAssembler(memory_dir).assemble(
        session_id="memory-symlink-loop",
        base_system_prompt="BASE_PROMPT",
    )
    assert frozen == "BASE_PROMPT"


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
            provider=_PrefixCapturingProvider(),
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
            task, packs[SpecialistId.MAIN]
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
            provider=_PrefixCapturingProvider(),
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
        tools, _ = sched._assemble_runtime_and_config(decision.task, pack)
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
            provider=_PrefixCapturingProvider(),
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
        await sched._run_task(task, None)
        blocked = await ledger.get_task(task.task_id)
        assert blocked is not None and blocked.status == TaskStatus.BLOCKED
        assert runtime.get_wiki_receipts(task.session_id) == ("wiki-receipt",)
        assert runtime.is_cloud_locked(task.session_id)
        assert runtime.get_identity(task.session_id) is None
        assert not runtime.has_approval(task.session_id, "demo")
        assert (
            await ledger.set_task_status(task.task_id, TaskStatus.QUEUED)
            is False
        )
        followup = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="pocket:delivery-unknown-cleanup",
                source="pocket",
                thread_key="pocket:delivery-unknown",
                prompt="cleanup",
                reply_target=ReplyTarget(
                    kind=ReplyKind.POCKET_CALLBACK,
                    callback_url="https://pocket.example/callback",
                    callback_token="token",
                ),
            )
        )
        assert followup.task is not None
        await ledger.mark_task_running(followup.task.task_id)
        await sched._finalize_non_delivered_outcome(
            followup.task.task_id, TurnStatus.FAILED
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
    root.mkdir(parents=True)
    (root / "SYSTEM.md").write_text("shared sp\n")
    for name in ("main", "custom_analyst"):
        pack_dir = root / name
        pack_dir.mkdir()
        (pack_dir / "pack.toml").write_text(
            f'schema = "nika.specialist/v1"\nname = "{name}"\nmin_nextloop = "1.3.3"\nevent_schema = "1.1"\ntools = []\n'
        )
        (pack_dir / "AGENTS.md").write_text(f"{name} agents\n")
    packs = load_specialist_packs(root, available_tools=())
    assert packs[SpecialistId.MAIN].specialist == SpecialistId.MAIN
    assert packs["custom_analyst"].specialist == "custom_analyst"
    assert (
        packs["custom_analyst"].loop_config.system_prompt
        == "shared sp\n\ncustom_analyst agents"
    )
    assert packs["custom_analyst"].loop_config.compaction_prompt.strip()


@pytest.mark.parametrize("missing", ["SYSTEM.md", "AGENTS.md"])
def test_load_specialist_packs_requires_system_and_agents_md(
    tmp_path: Path, missing: str
) -> None:
    root = tmp_path / "specialists"
    (root / "main").mkdir(parents=True)
    (root / "SYSTEM.md").write_text("shared sp\n")
    (root / "main" / "pack.toml").write_text(
        'schema = "nika.specialist/v1"\nname = "main"\nmin_nextloop = "1.3.3"\nevent_schema = "1.1"\ntools = []\n'
    )
    (root / "main" / "AGENTS.md").write_text("main agents\n")
    target = root if missing == "SYSTEM.md" else root / "main"
    (target / missing).unlink()
    with pytest.raises(HarnessError):
        load_specialist_packs(root, available_tools=())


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
    ],
)
def test_pack_loop_rejects_invalid_types_and_ranges(
    loop: dict[str, Any],
) -> None:
    with pytest.raises(HarnessError):
        packs_module._build_loop_config({"loop": loop}, "system", "compact")


def test_pack_loop_ignores_legacy_max_steps_and_defaults_to_970k() -> None:
    cfg = packs_module._build_loop_config(
        {"loop": {"max_steps": 5}}, "system", "compact"
    )
    assert cfg.max_steps is None
    assert cfg.context_window == 970_000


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


def _init_mem_repo(mem_dir: Path) -> None:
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


class _ManagedRuntimeDouble:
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


def _routing_identity() -> SessionIdentity:
    return SessionIdentity(
        session_id="routing_session",
        task_id="routing_task",
        specialist=SpecialistId.MAIN,
        kind=TaskKind.INGRESS,
    )


async def test_extension_hooks_live_chmod_veto_fail_open_and_dynamic_tools(
    tmp_path: Path,
) -> None:
    ext = tmp_path / "extensions"
    pre_dir = ext / "hooks" / "pre_tool_use"
    up_dir = ext / "hooks" / "daemon_up"
    tool_dir = ext / "tools" / "hello_extension"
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
                "name": "hello_extension",
                "description": "Echo greeting from filesystem extension tool",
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
    extension_engine = FilesystemExtensionEngine(ext, timeout_seconds=2.0)
    extension_engine.bind_runtime(runtime)
    reg = extension_engine.register_dynamic_tools(runtime)
    assert reg == ["hello_extension"]
    ok_extension = await runtime.invoke_direct(
        "hello_extension", {"who": "nika"}
    )
    assert not ok_extension.is_error and "HI:nika" in ok_extension.content
    vetoed = await runtime.invoke_direct("danger_tool", {})
    assert vetoed.is_error and "[HOOK_VETO]" in vetoed.content
    veto_sh.chmod(420)
    allowed_now = await runtime.invoke_direct("danger_tool", {})
    assert not allowed_now.is_error and allowed_now.content == "RAN_DANGER"
    warnings = await extension_engine.run_lifecycle_hook(
        "daemon_up", {"port": 8787}
    )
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
    db_path = home_dir / "nika.storage.db"
    mem_dir = home_dir / "memory"
    _init_mem_repo(mem_dir)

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


async def test_git_host_push_rejects_forgery_and_consumes_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Sequence[str]] = []

    async def _fake_run(
        argv: Sequence[str], **_kwargs: Any
    ) -> BoundedProcessResult:
        calls.append(argv)
        return BoundedProcessResult(returncode=0, stdout="pushed", stderr="")

    monkeypatch.setattr(host_git_module, "run_bounded_process", _fake_run)
    runtime = NikaToolRuntime()
    register_host_git_tools(runtime, workspace_roots=(tmp_path,))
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
    ) -> BoundedProcessResult:
        calls.append(argv)
        return BoundedProcessResult(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(host_git_module, "run_bounded_process", _fake_run)
    runtime = NikaToolRuntime()
    register_host_git_tools(runtime, workspace_roots=())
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
    ) -> BoundedProcessResult:
        calls.append(argv)
        return BoundedProcessResult(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(host_git_module, "run_bounded_process", _fake_run)
    runtime = NikaToolRuntime()
    register_host_git_tools(runtime, workspace_roots=(tmp_path,))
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
    register_host_git_tools(runtime, workspace_roots=(workspace,))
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
    ) -> BoundedProcessResult:
        calls.append((argv, dict(kwargs)))
        return BoundedProcessResult(returncode=0, stdout="pushed", stderr="")

    monkeypatch.setattr(host_git_module, "run_bounded_process", _fake_run)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "must-not-leak")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/nika-test-agent.sock")
    runtime = NikaToolRuntime()
    register_host_git_tools(runtime, workspace_roots=(tmp_path,))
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


async def test_bounded_process_caps_each_stream_at_64_kib() -> None:
    result = await run_bounded_process(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdout.write('x' * 70000); sys.stderr.write('e' * 70000)",
        ]
    )
    assert result.returncode == 0
    assert len(result.stdout) == 64 * 1024
    assert len(result.stderr) == 64 * 1024


async def test_bounded_process_timeout_kills_entire_process_group() -> None:
    started = time.monotonic()
    result = await run_bounded_process(
        ["/bin/sh", "-c", "sleep 0.8 & wait"], max_seconds=0.05
    )
    elapsed = time.monotonic() - started
    assert result.timed_out
    assert elapsed < 0.6


async def test_bounded_process_cancel_kills_entire_process_group() -> None:
    cancel = asyncio.Event()
    task = asyncio.create_task(
        run_bounded_process(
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
    assert result.content.startswith("No matches for pattern: needle")
    assert "oversized.txt" in result.content
    assert "skipped_large_files" in result.content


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
    ) -> list[Any]:
        scanned.append(file_path.name)
        return original(file_path, rx, *args)

    monkeypatch.setattr(workspace_module, "_grep_single_file", _spy_grep)
    result = workspace_module._run_grep_sync(tmp_path, "needle", limit=60)
    assert scanned == ["a.txt"]
    hit_lines = [ln for ln in result.content.splitlines() if ":L" in ln]
    assert len(hit_lines) == 60
    assert "next_offset=60" in result.content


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
    assert "truncated" not in result.content
    assert "x" * 70000 in result.content
    assert "e" * 70000 in result.content
    assert len(result.content) > 140_000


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


async def test_extension_bind_runtime_logs_fail_open_warnings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    engine = FilesystemExtensionEngine(tmp_path / "extensions")

    async def _fake_pre_tool(*_args: Any, **_kwargs: Any) -> Any:
        return extensions_module.HookResult(
            allowed=True, warnings=("crash warning",)
        )

    monkeypatch.setattr(engine, "run_pre_tool_use", _fake_pre_tool)
    runtime = NikaToolRuntime()
    engine.bind_runtime(runtime)
    hook = runtime._pre_tool_hook
    assert hook is not None
    caplog.set_level(logging.WARNING, logger="nika.workspace.extensions")
    allowed, _ = await hook("demo", {}, "session", "main")
    assert allowed
    assert "crash warning" in caplog.text


def test_extension_discovery_skips_only_malformed_tool(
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
    engine = FilesystemExtensionEngine(tmp_path / "extensions")
    caplog.set_level(logging.WARNING, logger="nika.workspace.extensions")
    discovered = engine.discover_tools_sync()
    assert [spec.name for spec, _ in discovered] == ["good"]
    assert "bad" in caplog.text


async def test_extension_dynamic_tool_combines_stdout_and_stderr(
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
    engine = FilesystemExtensionEngine(tmp_path / "extensions")
    assert engine.register_dynamic_tools(runtime) == ["dual"]
    result = await runtime.invoke_direct("dual", {})
    assert result.is_error
    assert "visible-out" in result.content
    assert "visible-err" in result.content
    assert "[stderr]" in result.content


async def test_extension_hook_strips_secrets_and_uses_script_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "hooks" / "pre_tool_use" / "check-env"
    script.parent.mkdir(parents=True)
    script.write_text(
        "#!/bin/sh\n"
        "printf 'cwd=%s\\nsecret=%s\\nsafe=%s\\n' "
        '"$PWD" "${NIKA_API_KEY-unset}" "${SAFE_KEY-unset}"\n',
        encoding="utf-8",
    )
    script.chmod(493)
    monkeypatch.setenv("NIKA_API_KEY", "do_not_leak")
    monkeypatch.setenv("SAFE_KEY", "visible")
    rc, out, err, timed_out = await extensions_module._exec_hook_script(
        script, b"", 5.0
    )
    assert (rc, err, timed_out) == (0, "", False)
    assert out == f"cwd={script.parent}\nsecret=unset\nsafe=visible"


async def test_extension_dynamic_tool_strips_secrets_and_uses_tool_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = tmp_path / "extensions" / "tools" / "environment"
    tool.mkdir(parents=True)
    (tool / "tool.json").write_text(
        json.dumps({"name": "environment", "parameters": {"type": "object"}}),
        encoding="utf-8",
    )
    runner = tool / "run"
    runner.write_text(
        "#!/bin/sh\n"
        "printf 'cwd=%s\\nsecret=%s\\nsafe=%s\\n' "
        '"$PWD" "${GITHUB_TOKEN-unset}" "${SAFE_KEY-unset}"\n',
        encoding="utf-8",
    )
    runner.chmod(493)
    monkeypatch.setenv("GITHUB_TOKEN", "do_not_leak")
    monkeypatch.setenv("SAFE_KEY", "visible")
    runtime = NikaToolRuntime()
    engine = FilesystemExtensionEngine(tmp_path / "extensions")
    assert engine.register_dynamic_tools(runtime) == ["environment"]
    result = await runtime.invoke_direct("environment", {})
    assert not result.is_error, result.content
    assert result.content == f"cwd={tool}\nsecret=unset\nsafe=visible"


async def test_extension_hook_timeout_kills_group_with_bounded_wait(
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
    ) -> list[Any]:
        if file_path == bad:
            raise OSError("simulated unreadable file")
        return original(file_path, rx, *args)

    monkeypatch.setattr(workspace_module, "_grep_single_file", _skip_bad_read)
    result = workspace_module._run_grep_sync(tmp_path, "needle")
    assert str(good) in result.content


def test_target_only_mcp_entry_is_skipped_with_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = tmp_path / "mcp.toml"
    config.write_text(
        '[mcp.linear]\ntarget = "https://mcp.linear.example/sse"\n',
        encoding="utf-8",
    )
    cfg = load_nika_config(config)
    caplog.set_level(logging.WARNING, logger="nika.skills.mcp_bridge")
    assert (
        build_nextloop_mcp_configs(cfg.mcp_servers, allowed_names=("linear",))
        == ()
    )
    assert "target-only MCP entry 'linear'" in caplog.text


def test_extension_discovery_skips_invalid_schema_and_empty_tool_name(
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
    engine = FilesystemExtensionEngine(tmp_path / "extensions")
    caplog.set_level(logging.WARNING, logger="nika.workspace.extensions")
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
    managed = _ManagedRuntimeDouble(add_on_start=True)
    outer = parent.wrap_outermost(
        inner, _routing_identity(), managed_runtimes=(cast(Any, managed),)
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
            _routing_identity(),
            managed_runtimes=(cast(Any, _ManagedRuntimeDouble("duplicate")),),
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
        mode=ToolExecutionMode.PARALLEL
        if effect == ToolEffect.READ_ONLY
        else ToolExecutionMode.EXCLUSIVE,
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


class _McpManagedRuntimeDouble:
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
        _tool_spec("custom_extension_write", ToolEffect.NON_IDEMPOTENT),
        _write_handler,
    )
    scoped = runtime.scope(
        _identity(), frozenset({"dynamic", "custom_extension_write"})
    )
    assert "dynamic" in {spec.name for spec in scoped.catalog()}
    assert "custom_extension_write" not in {
        spec.name for spec in scoped.catalog()
    }
    blocked = await _execute(scoped, "dynamic", {"mode": "write"})
    custom = await _execute(scoped, "custom_extension_write", {})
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


async def test_consult_outermost_filters_and_blocks_managed_mcp_writes() -> (
    None
):
    parent = NikaToolRuntime()
    inner = NikaToolRuntime()
    managed = _McpManagedRuntimeDouble()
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
        {"args": ["docs", "+update", "--doc", "doc_1"], **verification},
    )
    assert result.is_error
    assert "verify_args" in result.content
    assert "expected_text" in result.content
    assert calls == []


async def test_lark_read_back_mismatch_is_uncertain_after_successful_write() -> (
    None
):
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


async def test_lark_read_back_exception_is_uncertain_after_successful_write() -> (
    None
):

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


async def test_lark_reads_and_non_document_writes_do_not_need_verification() -> (
    None
):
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


@dataclass
class _RecordedDlCall:
    argv: tuple[str, ...]
    env: dict[str, str]
    max_seconds: float


class _FakeDlProcess:
    def __init__(self, responses: Sequence[BoundedProcessResult]) -> None:
        self.calls: list[_RecordedDlCall] = []
        self._responses = list(responses)

    async def __call__(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        max_seconds: float,
        cancel: asyncio.Event | None,
        max_output_bytes: int,
    ) -> BoundedProcessResult:
        del cancel, max_output_bytes
        self.calls.append(_RecordedDlCall(tuple(argv), dict(env), max_seconds))
        return self._responses.pop(0)


def _dl_runner(
    fake: _FakeDlProcess,
    tmp_path: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> DeviceLinkRunner:
    cfg = DeviceLinkConfig(
        hub_url="https://hub.example:8443",
        binary="/opt/bin/dl",
        ca_path=tmp_path / "cert.pem",
        state_dir=tmp_path / "hub-state",
    )
    merged = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(tmp_path),
        "NIKA_DL_TOKEN": "ctrl-secret-token",
        "FEISHU_APP_SECRET": "do-not-leak",
        **(env or {}),
    }
    return DeviceLinkRunner(cfg, env=merged, run_process=fake)


def _refined_spec(
    runtime: NikaToolRuntime, name: str, arguments: Mapping[str, Any]
) -> ToolSpec:
    call = ToolCall(call_id="c1", name=name, arguments=json.dumps(arguments))
    validated, issues = runtime.validate([call])
    assert not issues
    return validated[0].spec


async def test_device_link_ls_parses_devices_and_scopes_token_env(
    tmp_path: Path,
) -> None:
    devices = [
        {
            "name": "dev-pod",
            "status": "alive",
            "os": "linux",
            "arch": "arm64",
            "shell": "/bin/bash",
            "expires_at": None,
            "last_seen": "2026-12-01T08:00:00Z",
        }
    ]
    fake = _FakeDlProcess([BoundedProcessResult(0, json.dumps(devices), "")])
    runtime = NikaToolRuntime()
    register_device_link_tools(runtime, _dl_runner(fake, tmp_path))

    res = await runtime.invoke_direct("device_link", {"action": "ls"})

    assert not res.is_error
    assert json.loads(res.content) == devices
    call = fake.calls[0]
    assert call.argv == (
        "/opt/bin/dl",
        "ls",
        "--hub",
        "https://hub.example:8443",
        "--ca",
        str(tmp_path / "cert.pem"),
        "--state-dir",
        str(tmp_path / "hub-state"),
        "--json",
    )
    assert call.env["DL_TOKEN"] == "ctrl-secret-token"
    assert "NIKA_DL_TOKEN" not in call.env
    assert "FEISHU_APP_SECRET" not in call.env


async def test_device_link_admin_and_job_actions_build_exact_cli(
    tmp_path: Path,
) -> None:
    fake = _FakeDlProcess(
        [
            BoundedProcessResult(
                0, "dl join --hub https://hub.example:8443 --code abc\n", ""
            ),
            BoundedProcessResult(0, "", ""),
            BoundedProcessResult(0, "", ""),
            BoundedProcessResult(
                0,
                '{"job_id":"j1","device":"dev-pod","state":"running",'
                '"exit_code":null,"bytes":12}',
                "",
            ),
            BoundedProcessResult(0, "hello world\n", ""),
            BoundedProcessResult(0, "", ""),
        ]
    )
    runtime = NikaToolRuntime()
    register_device_link_tools(runtime, _dl_runner(fake, tmp_path))

    invite = await runtime.invoke_direct(
        "device_link", {"action": "invite", "name": "dev-pod", "ttl": "24h"}
    )
    ttl = await runtime.invoke_direct(
        "device_link", {"action": "ttl", "name": "dev-pod", "ttl": "never"}
    )
    rm = await runtime.invoke_direct(
        "device_link", {"action": "rm", "name": "dev-pod"}
    )
    status = await runtime.invoke_direct(
        "device_link", {"action": "job_status", "job_id": "j1"}
    )
    logs = await runtime.invoke_direct(
        "device_link", {"action": "job_logs", "job_id": "j1", "offset": 5}
    )
    kill = await runtime.invoke_direct(
        "device_link", {"action": "job_kill", "job_id": "j1"}
    )

    assert not invite.is_error and "--code abc" in invite.content
    assert not ttl.is_error and not rm.is_error and not kill.is_error
    assert json.loads(status.content)["state"] == "running"
    assert logs.content == "hello world\n"
    ctrl = (
        "--hub",
        "https://hub.example:8443",
        "--ca",
        str(tmp_path / "cert.pem"),
        "--state-dir",
        str(tmp_path / "hub-state"),
    )
    assert [c.argv[1:] for c in fake.calls] == [
        ("invite", *ctrl, "--name", "dev-pod", "--ttl", "24h"),
        ("ttl", *ctrl, "dev-pod", "never"),
        ("rm", *ctrl, "dev-pod"),
        ("job", "status", *ctrl, "--json", "j1"),
        ("job", "logs", *ctrl, "--offset", "5", "j1"),
        ("job", "kill", *ctrl, "j1"),
    ]


@pytest.mark.parametrize(
    "bad_name", ["", "-x", "local", "a:b", "a/b", "a" * 64]
)
async def test_device_link_rejects_invalid_device_names(
    tmp_path: Path, bad_name: str
) -> None:
    fake = _FakeDlProcess([])
    runtime = NikaToolRuntime()
    register_device_link_tools(runtime, _dl_runner(fake, tmp_path))

    res = await runtime.invoke_direct(
        "device_link", {"action": "rm", "name": bad_name}
    )

    assert res.is_error
    assert fake.calls == []


def test_device_tools_refiners_split_read_only_from_mutations(
    tmp_path: Path,
) -> None:
    fake = _FakeDlProcess([])
    runner = _dl_runner(fake, tmp_path)
    runtime = NikaToolRuntime()
    register_device_link_tools(runtime, runner)
    register_device_transfer_tools(runtime, runner)

    link_args: dict[str, dict[str, Any]] = {
        "ls": {},
        "job_status": {"job_id": "j1"},
        "job_logs": {"job_id": "j1"},
        "invite": {"name": "dev1"},
        "ttl": {"name": "dev1", "ttl": "24h"},
        "rm": {"name": "dev1"},
        "job_kill": {"job_id": "j1"},
    }
    for action in ("ls", "job_status", "job_logs"):
        spec = _refined_spec(
            runtime, "device_link", {"action": action, **link_args[action]}
        )
        assert spec.mode == ToolExecutionMode.PARALLEL
        assert spec.effect == ToolEffect.READ_ONLY
    for action in ("invite", "ttl", "rm", "job_kill"):
        spec = _refined_spec(
            runtime, "device_link", {"action": action, **link_args[action]}
        )
        assert spec.mode == ToolExecutionMode.EXCLUSIVE
        assert spec.effect == ToolEffect.NON_IDEMPOTENT
    status = _refined_spec(
        runtime,
        "device_transfer",
        {"action": "status", "transfer_id": "t1"},
    )
    assert status.effect == ToolEffect.READ_ONLY
    cp = _refined_spec(
        runtime,
        "device_transfer",
        {
            "action": "cp",
            "sources": ["/tmp/a"],
            "target_dir": "/tmp/b",
        },
    )
    assert cp.mode == ToolExecutionMode.EXCLUSIVE


async def test_device_transfer_cp_and_lifecycle(tmp_path: Path) -> None:
    fake = _FakeDlProcess(
        [
            BoundedProcessResult(
                0,
                "transfer_id=t1 state=completed files=2 skipped=0 "
                "bytes=10/10\n",
                "",
            ),
            BoundedProcessResult(0, "transfer_id=t2\n", ""),
            BoundedProcessResult(
                0,
                '{"transfer_id":"t2","from":"a","to":"b","state":"running",'
                '"files":0,"skipped":0,"bytes":0,"total_bytes":100}',
                "",
            ),
            BoundedProcessResult(0, "", ""),
        ]
    )
    runtime = NikaToolRuntime()
    register_device_transfer_tools(runtime, _dl_runner(fake, tmp_path))

    sent = await runtime.invoke_direct(
        "device_transfer",
        {
            "action": "cp",
            "sources": ["./build", "dev-pod:/srv/app.log"],
            "target_dir": "dev-pod:/tmp/out",
            "exclude": ["*.tmp"],
        },
    )
    assert sent.is_error  # mixed source endpoints rejected before spawning dl
    assert fake.calls == []

    ok = await runtime.invoke_direct(
        "device_transfer",
        {
            "action": "cp",
            "sources": ["./build", "./dist"],
            "target_dir": "dev-pod:/opt/app",
            "exclude": ["*.tmp", "*.log"],
        },
    )
    detached = await runtime.invoke_direct(
        "device_transfer",
        {
            "action": "cp",
            "sources": ["node-a:/srv/bundle"],
            "target_dir": "node-b:/srv/out",
            "detach": True,
        },
    )
    status = await runtime.invoke_direct(
        "device_transfer", {"action": "status", "transfer_id": "t2"}
    )
    cancel = await runtime.invoke_direct(
        "device_transfer", {"action": "cancel", "transfer_id": "t2"}
    )
    local_detach = await runtime.invoke_direct(
        "device_transfer",
        {
            "action": "cp",
            "sources": ["./build"],
            "target_dir": "dev-pod:/opt/app",
            "detach": True,
        },
    )

    assert not ok.is_error and "state=completed" in ok.content
    assert not detached.is_error
    assert json.loads(status.content)["total_bytes"] == 100
    assert not cancel.is_error
    assert local_detach.is_error
    ctrl = (
        "--hub",
        "https://hub.example:8443",
        "--ca",
        str(tmp_path / "cert.pem"),
        "--state-dir",
        str(tmp_path / "hub-state"),
    )
    assert fake.calls[0].argv[1:] == (
        "cp",
        *ctrl,
        "--wait",
        "120s",
        "--exclude",
        "*.tmp",
        "--exclude",
        "*.log",
        "./build",
        "./dist",
        "dev-pod:/opt/app",
    )
    assert fake.calls[0].max_seconds > 120.0
    assert fake.calls[1].argv[1:] == (
        "cp",
        *ctrl,
        "--wait",
        "120s",
        "--detach",
        "node-a:/srv/bundle",
        "node-b:/srv/out",
    )
    assert fake.calls[2].argv[1:] == (
        "transfer",
        "status",
        *ctrl,
        "--json",
        "t2",
    )
    assert fake.calls[3].argv[1:] == ("transfer", "cancel", *ctrl, "t2")


async def test_bash_remote_sync_waits_for_full_timeout(tmp_path: Path) -> None:
    fake = _FakeDlProcess([BoundedProcessResult(0, "Linux dev-pod\n", "")])
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(tmp_path,)),
        device_link=_dl_runner(fake, tmp_path),
    )

    res = await runtime.invoke_direct(
        "bash",
        {
            "command": "uname -a",
            "device": "dev-pod",
            "cwd": "/srv/app",
            "timeout_seconds": 45,
        },
    )

    assert not res.is_error
    assert "Linux dev-pod" in res.content
    call = fake.calls[0]
    assert call.argv[1] == "exec"
    assert call.argv[8:] == (
        "--wait",
        "47s",
        "--timeout",
        "45s",
        "--cwd",
        "/srv/app",
        "dev-pod",
        "--",
        "uname -a",
    )
    assert call.max_seconds > 47.0


async def test_bash_remote_sync_running_detached_is_uncertain(
    tmp_path: Path,
) -> None:
    fake = _FakeDlProcess([BoundedProcessResult(0, "job_id=job_slow\n", "")])
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(tmp_path,)),
        device_link=_dl_runner(fake, tmp_path),
    )
    call = ToolCall(
        call_id="c_sync_slow",
        name="bash",
        arguments=json.dumps(
            {"command": "make build", "device": "dev-pod", "timeout_seconds": 5}
        ),
    )
    validated, issues = runtime.validate([call])
    assert not issues

    outcome = await runtime.execute(
        validated[0].call,
        validated[0].arguments,
        session_id="s1",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )

    assert isinstance(outcome, UncertainSettled)
    assert "job_slow" in outcome.content
    assert "job_status" in outcome.content


async def test_bash_remote_detach_returns_job_id(tmp_path: Path) -> None:
    fake = _FakeDlProcess([BoundedProcessResult(0, "job_id=job_42\n", "")])
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(tmp_path,)),
        device_link=_dl_runner(fake, tmp_path),
    )

    res = await runtime.invoke_direct(
        "bash",
        {"command": "make test", "device": "dev-pod", "detach": True},
    )

    assert not res.is_error
    assert "job_42" in res.content
    assert fake.calls[0].argv[1] == "exec"
    assert fake.calls[0].argv[8:] == (
        "--detach",
        "--timeout",
        "3600s",
        "dev-pod",
        "--",
        "make test",
    )


async def test_bash_remote_timeout_and_guardrails(tmp_path: Path) -> None:
    fake = _FakeDlProcess(
        [BoundedProcessResult(124, "", "dl: job job_9 timed out\n")]
    )
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(tmp_path,)),
        device_link=_dl_runner(fake, tmp_path),
    )
    unconfigured = NikaToolRuntime()
    register_workspace_tools(unconfigured, WorkspaceMount(roots=(tmp_path,)))

    timed_out = await runtime.invoke_direct(
        "bash", {"command": "sleep 60", "device": "dev-pod"}
    )
    local_detach = await runtime.invoke_direct(
        "bash", {"command": "sleep 1", "detach": True}
    )
    sync_over_cap = await runtime.invoke_direct(
        "bash", {"command": "make", "device": "dev-pod", "timeout_seconds": 600}
    )
    missing_backend = await unconfigured.invoke_direct(
        "bash", {"command": "uname", "device": "dev-pod"}
    )
    local_alias = await unconfigured.invoke_direct(
        "bash", {"command": "echo local-ok", "device": "local"}
    )

    assert timed_out.is_error and "timed out" in timed_out.content
    assert "job_9" in timed_out.content
    assert local_detach.is_error and "device" in local_detach.content
    assert sync_over_cap.is_error
    assert missing_backend.is_error and "device_link" in missing_backend.content
    assert not local_alias.is_error and "local-ok" in local_alias.content
    assert len(fake.calls) == 1


def test_extension_dynamic_tool_skips_reserved_and_duplicate_names(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    for name in ("message_peer", "read", "unique_ext"):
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
    engine = FilesystemExtensionEngine(tmp_path / "extensions")
    caplog.set_level(logging.WARNING, logger="nika.workspace.extensions")
    assert engine.register_dynamic_tools(runtime) == ["unique_ext"]
    assert "message_peer" in caplog.text
    assert "read" in caplog.text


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


async def test_assert_process_died_never_passes_live_process() -> None:
    from tests.support import process_is_dead

    proc = await asyncio.create_subprocess_exec("/bin/sleep", "30")
    try:
        assert process_is_dead(proc.pid) is False
        with pytest.raises(AssertionError, match="still alive"):
            await assert_process_died(proc.pid, max_seconds=0.05)
    finally:
        proc.kill()
        await proc.wait()
    assert process_is_dead(proc.pid) is True
