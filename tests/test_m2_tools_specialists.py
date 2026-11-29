"""M2 Verifier: lark-cli auth/read-back/guardrails, KV-cache freeze, isolation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import signal
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from nextloop import (
    CandidateRequest,
    Completed,
    FinishReason,
    HarnessError,
    LoopConfig,
    ModelResponse,
    SQLiteEventStore,
    ToolCall,
    ToolConfig,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
    TurnStatus,
)

from nika import lark_tools as lark_tools_module
from nika import packs as packs_module
from nika.cli import ALL_DECLARED_TOOLS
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
from nika.db import NikaLedger
from nika.feishu import RecordedFeishuTransport
from nika.lark_tools import CliResult, register_lark_cli_tools
from nika.memory_prefix import FrozenPrefixAssembler
from nika.packs import SpecialistPack, load_specialist_packs
from nika.proc import run_bounded_process
from nika.scheduler import ORCHESTRATION_TOOLS, NikaScheduler, SchedulerDeps
from nika.sessions import register_session_tools
from nika.tools import NikaToolRuntime, OutermostToolRuntime

REPO_ROOT = Path(__file__).resolve().parent.parent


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
    for _ in range(200):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"Background child process is still alive: {pid}")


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

    # 1. lark_read allows read-only query and rejects mutations.
    ok_read = await runtime.invoke_direct(
        "lark_read", {"args": ["im", "+chat-list"]}
    )
    assert not ok_read.is_error
    bad_write = await runtime.invoke_direct(
        "lark_read", {"args": ["docs", "delete", "doc_1"]}
    )
    assert bad_write.is_error and "rejects mutating" in bad_write.content

    # 2. lark_full requires a single-use server-side high-risk grant.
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

    # 3. Auth expiry (exit code 3 + authentication) returns actionable hint.
    exp = await runtime.invoke_direct(
        "lark_read", {"args": ["docs", "get", "expired_probe"]}
    )
    assert exp.is_error and "LARK_AUTH_REQUIRED" in exp.content
    assert "lark-cli auth login" in exp.content

    # 4. Mandatory post-write read-back catches silent drops.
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
    (mem / "MEMORY.md").write_text("# Memory v1\n- active: M2\n", encoding="utf-8")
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
    # Verify eval pack remains strictly read-only (zero write tools).
    eval_tools = packs[SpecialistId.EVAL].tools
    assert not (eval_tools & {"write", "edit", "bash", "lark_full"})
    # Verify main pack has no bash or write tools.
    main_tools = packs[SpecialistId.MAIN].tools
    assert not (main_tools & {"write", "edit", "bash", "lark_full"})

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
        # Turn 1 on session A -> freezes v1 prefix.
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

        # Mutate MEMORY.md and roles/main.md on disk!
        (mem / "MEMORY.md").write_text("# Memory v2\n- updated\n", encoding="utf-8")
        (mem / "roles" / "main.md").write_text(
            "# Main Role v2\n", encoding="utf-8"
        )

        # Re-assembling for the SAME session_id MUST keep exact same byte hash.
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

        # A NEW session immediately loads updated Memory v2 + Main Role v2.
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

        # Consult depth=1 nested call must be hard-rejected.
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
            {
                "specialist": "top_talent",
                "artifact": "code",
                "question": "ok?",
            },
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
        "lark_full",
        {
            "args": ["api", "POST"],
            "verify_args": verify_args,
        },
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
            "import sys; data = sys.stdin.buffer.read(); "
            "sys.stdout.buffer.write(data + b'x' * 100); "
            "sys.stderr.buffer.write(b'e' * 100)",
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
            [
                "/bin/sh",
                "-c",
                f"/bin/sleep 60 & echo $! > {pid_file}; wait",
            ],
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
    script = (
        "import json, sys; sys.stdout.write(json.dumps("
        "{'ok': True, 'text': 'x' * 100000 + 'EXPECTED_MARKER'}))"
    )

    async def _spawn(*_args: Any, **kwargs: Any) -> Any:
        return await real_spawn(sys.executable, "-c", script, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn)
    result = await lark_tools_module._default_lark_cli_runner([])

    assert len(result.stdout) > 100_000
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
    assert lark_tools_module._command_position_args(
        ["docs", "--", "get"]
    ) == ["docs", "get"]
    assert lark_tools_module._command_position_args(
        ["docs", "--", "--as=bot", "get"]
    ) == ["docs", "--as=bot", "get"]


def test_lark_inline_api_write_is_high_risk() -> None:
    args = ["api", "--format=json", "POST", "/x"]
    assert lark_tools_module._is_high_risk_command(args)
    assert not lark_tools_module._is_read_only_command(args)


def test_lark_inline_identity_read_only_command_is_valid() -> None:
    assert lark_tools_module._is_read_only_command(
        ["docs", "--as=user", "get"]
    )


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
        _fake_runner,
        ["docs", "read_doc", "--as=bot"],
        "",
        "user",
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
    (memory_dir / "roles").symlink_to(
        outside_roles, target_is_directory=True
    )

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
            return name == "session_ctl", "outermost veto"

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
        assert hook_calls == [
            "skill_view",
            "read_tool_result",
            "session_ctl",
        ]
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
        tools, _ = sched._assemble_runtime_and_config(
            decision.task, pack, ()
        )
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
            'schema = "nika.specialist/v1"\n'
            f'name = "{name}"\n'
            'min_nextloop = "1.1.0rc1"\n'
            'event_schema = "1.1"\n'
            "tools = []\n"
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
        packs_module._build_loop_config(
            {"loop": loop}, "system", "compact"
        )


_UNSAFE_RAW_API_CASES = (
    ("api", "--json", "PATCH", "/open-apis/docx/v1/documents/x"),
    ("api", "-v", "POST", "/open-apis/docx/v1/documents"),
    ("api",),
    ("api", "--unknown", "GET", "/open-apis/bot/v3/info"),
    (
        "api",
        "GET",
        "/open-apis/im/v1/files/x/download",
        "--output",
        "/tmp/pwn",
    ),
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
