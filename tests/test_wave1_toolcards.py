"""Wave 1 (#14/#15/#16): redaction, tool projection, diffs, and dispatch API."""

from __future__ import annotations

import asyncio
import difflib
import json
import sqlite3
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import (
    CandidateRequest,
    Completed,
    FinishReason,
    ModelResponse,
    ToolCall,
    ToolContext,
)

import nika.daemon.export as export_mod
from nika.contracts import (
    IngressEnvelope,
    IngressSource,
    PeerMessageRequest,
    ReplyKind,
    ReplyTarget,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.core.tools import NikaToolRuntime
from nika.error_view import redact_display_text, redact_secrets
from nika.im.feishu import FeishuAdapter, RecordedFeishuTransport
from nika.runtime.dispatch_view import dispatch_preview, parse_dispatch_prompt
from nika.runtime.events import UnifiedPreviewBridge, _clip
from nika.runtime.history_view import compact_history_events
from nika.runtime.scheduler import NikaScheduler
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from nika.workspace.workspace import (
    WorkspaceMount,
    _edit_metadata,
    register_workspace_tools,
)
from tests.support import (
    build_ledger_store,
    make_minimal_packs,
    make_scheduler_deps,
)

_FAKE_SK = "sk-" + "wave1_" + "a" * 32
_FAKE_GHP = "ghp_" + "G" * 36
_FAKE_AKIA = "AKIA" + "B" * 16
_FAKE_GOOGLE = "AIza" + "C" * 35
_FAKE_SLACK = "xoxb-" + "1234567890-" + "d" * 24
_FAKE_PAT = "github_pat_" + "E" * 28
_FAKE_SESSION = "sess_" + "f" * 40

_ALL_SECRETS = (
    _FAKE_SK,
    _FAKE_GHP,
    _FAKE_AKIA,
    _FAKE_GOOGLE,
    _FAKE_SLACK,
    _FAKE_PAT,
    _FAKE_SESSION,
    "quoted space secret",
    "env-secret-value",
)


def _secret_payload() -> str:
    pem = (
        "-----BEGIN RSA " + "PRIVATE KEY-----\n"
        + "MIIE" * 8
        + "\n-----END RSA " + "PRIVATE KEY-----"
    )
    return "\n".join(
        [
            'export OPENAI_API_KEY="sk-test quoted space secret"',
            f"AWS_ACCESS_KEY_ID={_FAKE_AKIA}",
            "SSH_AUTH_SOCK=/tmp/secret-agent.sock",
            "FEISHU_APP_SECRET=env-secret-value",
            f"Authorization: Bearer {_FAKE_SK}",
            f"Cookie: nika_session={_FAKE_SESSION}; theme=dark",
            f"Set-Cookie: nika_session={_FAKE_SESSION}; HttpOnly",
            f"tokens: {_FAKE_GHP} {_FAKE_PAT} {_FAKE_SLACK} {_FAKE_GOOGLE}",
            f"https://api.example.com/v1?api_key={_FAKE_SK}&ok=1",
            pem,
        ]
    )


def _assert_no_secrets(text: str) -> None:
    for needle in (
        *_ALL_SECRETS,
        "secret-agent.sock",
        "MIIEMIIE",
        "sk-test",
    ):
        assert needle not in text, f"leaked {needle!r}"


def test_unified_redaction_covers_all_shapes_and_is_idempotent() -> None:
    assert export_mod._redact_secrets is redact_secrets
    raw = _secret_payload()
    once = redact_display_text(raw)
    twice = redact_display_text(once)
    assert once == twice
    _assert_no_secrets(once)
    assert "[REDACTED]" in once
    for key in (
        "POCKET_TOKEN",
        "ANTHROPIC_API_KEY",
        "MOONSHOT_API_KEY",
        "KIMI_API_KEY",
        "MY_CREDENTIALS",
        "DB_PASSWORD",
        "CUSTOM_SERVICE_ACCESS_TOKEN",
    ):
        red = redact_display_text(f"{key}=supersecret_{key}_value")
        assert f"supersecret_{key}_value" not in red, key


class _SecretToolProvider:
    """Emits one edit call and one secret-spewing tool call, then finishes."""

    def __init__(self, file_path: Path, big_output: str) -> None:
        self.file_path = file_path
        self.big_output = big_output
        self.calls_made = False

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del request, attempt, cancel
        if not self.calls_made:
            self.calls_made = True
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "call_edit_1",
                        "edit",
                        json.dumps(
                            {
                                "path": str(self.file_path),
                                "old_text": "old line",
                                "new_text": f"new line {_FAKE_SK}",
                            }
                        ),
                        operation_id="op_edit_1",
                    ),
                    ToolCall(
                        "call_dump_2",
                        "dump_secrets",
                        json.dumps({"note": _FAKE_GHP}),
                        operation_id="op_dump_2",
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        return ModelResponse(content="done", finish_reason=FinishReason.STOP)


async def test_tool_projection_redacts_sqlite_sse_and_both_history_modes(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "w1.db")
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "demo.txt"
    target.write_text("old line\nkeep\n", encoding="utf-8")
    secret_block = _secret_payload()
    split_output = "A" * 8170 + _FAKE_SK + "\n" + secret_block + "\nB" * 300
    runtime = NikaToolRuntime()
    register_workspace_tools(runtime, WorkspaceMount(roots=(ws,)))

    def _dump(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        del args, ctx
        return Completed(split_output)

    from nextloop import ToolEffect, ToolExecutionMode, ToolSpec

    runtime.register(
        ToolSpec(
            name="dump_secrets",
            description="dump",
            parameters={"type": "object", "properties": {}},
            mode=ToolExecutionMode.PARALLEL,
            effect=ToolEffect.READ_ONLY,
        ),
        _dump,
    )
    packs = make_minimal_packs(SpecialistId.MAIN)
    from dataclasses import replace

    packs[SpecialistId.MAIN] = replace(
        packs[SpecialistId.MAIN],
        tools=frozenset({"edit", "dump_secrets"}),
    )
    provider = _SecretToolProvider(target, split_output)
    deps = make_scheduler_deps(storage, provider, runtime, packs=packs)
    sched = NikaScheduler(deps)
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=sched,
                allowlist=frozenset(),
                transport=RecordedFeishuTransport(),
            ),
            auth=auth,
            scheduler=sched,
            ledger=storage.ledger,
            event_bus=deps.event_bus,
        )
    )
    try:
        tid = await sched.ingest(
            IngressEnvelope(
                event_id="ev_w1",
                source=IngressSource.WEB,
                thread_key="web:w1",
                prompt="run tools",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        task = await storage.ledger.get_task(tid)
        assert task is not None and task.status == TaskStatus.DONE

        # Model-facing text must remain unchanged ("Edited <path>").
        raw_db = sqlite3.connect(tmp_path / "w1.db")
        try:
            rows = raw_db.execute(
                "SELECT payload_json FROM output_events"
            ).fetchall()
        finally:
            raw_db.close()
        all_payloads = "\n".join(r[0] for r in rows)
        _assert_no_secrets(all_payloads)

        step_tools: list[dict[str, Any]] = []
        for (payload_json,) in rows:
            data = json.loads(payload_json)
            if data.get("tools"):
                step_tools.extend(
                    t for t in data["tools"] if t.get("call_id")
                )
        edit_tool = next(t for t in step_tools if t["name"] == "edit")
        dump_tool = next(t for t in step_tools if t["name"] == "dump_secrets")
        assert edit_tool["call_id"] == "call_edit_1"
        assert edit_tool["output"].startswith("Edited ")
        edit_meta = edit_tool["edit"]
        assert edit_meta["added_lines"] == 1
        assert edit_meta["removed_lines"] == 1
        assert "--- a/demo.txt" in edit_meta["diff"]
        _assert_no_secrets(edit_meta["diff"])
        assert dump_tool["call_id"] == "call_dump_2"
        assert dump_tool["output_truncated"] is True
        assert len(dump_tool["output"].encode("utf-8")) <= 8192
        assert len(dump_tool["args"].encode("utf-8")) <= 8192
        assert dump_tool["total_output_chars"] == len(split_output)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test.local",
        ) as client:
            client.cookies.set(
                "nika_session", auth.login("127.0.0.1", "pw").token
            )
            async with client.stream(
                "GET", f"/api/threads/web:w1/events?limit={len(rows)}"
            ) as sse:
                body = bytearray()
                async for chunk in sse.aiter_bytes():
                    body.extend(chunk)
            _assert_no_secrets(body.decode("utf-8", errors="replace"))
            for compact in ("0", "1"):
                hist = await client.get(
                    f"/api/threads/web:w1/history?compact={compact}"
                )
                assert hist.status_code == 200
                _assert_no_secrets(hist.text)
    finally:
        await sched.close()
        await storage.close()


async def test_huge_output_many_tools_and_event_loop_heartbeat(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "huge.db")
    bus = deps_bus = make_scheduler_deps(
        storage, object(), NikaToolRuntime()
    ).event_bus
    assert bus is not None and deps_bus is bus
    bridge = UnifiedPreviewBridge(
        bus=bus,
        thread_key="web:huge",
        task_id="t_huge",
        session_id="s_huge",
        specialist="main",
        store=storage.store,
    )
    from nextloop import EventType, NewEvent, SurfaceOp

    epoch, seq, _ = await storage.store.attach_writer("s_huge", force=True)
    events = [
        NewEvent(
            EventType.TURN_START,
            1,
            0,
            surface_op=SurfaceOp.APPEND,
            payload={"input_id": "i"},
        ),
        NewEvent(EventType.STEP_START, 1, 1, surface_op=SurfaceOp.APPEND),
    ]
    huge = "log line\n" * 1_200_000 + _FAKE_SK
    for idx in range(6):
        cid = f"c_{idx}"
        args = json.dumps({"command": f"echo {idx} " + "x" * 5000})
        events.append(
            NewEvent(
                EventType.TOOL_CALL,
                1,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "call_id": cid,
                    "name": "bash",
                    "arguments": args,
                    "operation_id": f"op_{idx}",
                },
            )
        )
        out = huge if idx == 0 else f"ok {idx}\n"
        events.append(
            NewEvent(
                EventType.TOOL_RESULT,
                1,
                1,
                surface_op=SurfaceOp.APPEND,
                payload={
                    "call_id": cid,
                    "outcome": {
                        "kind": "completed",
                        "content": out,
                        "is_error": False,
                    },
                    "duration_ms": 5,
                },
            )
        )
    await storage.store.append("s_huge", epoch, seq + 1, events)

    async def _measure_max_stall_ms() -> float:
        stalls: list[float] = []
        stop = asyncio.Event()

        async def _heartbeat() -> None:
            last = time.perf_counter()
            while not stop.is_set():
                await asyncio.sleep(0.005)
                now = time.perf_counter()
                stalls.append((now - last) * 1000)
                last = now

        # Re-arm the emitted-step watermark so every round re-projects.
        bridge._last_emitted_tool_step = 0
        hb = asyncio.create_task(_heartbeat())
        try:
            await bridge._emit_settled_tools(1)
        finally:
            stop.set()
            await hb
        return max(stalls) if stalls else 0.0

    # A loaded CI runner parks one heartbeat gap (229ms observed); a real
    # regression (projecting the 9900-line diff on the event loop) stalls in
    # every round. Take best-of-3 so one hiccup cannot fail the run while a
    # systematic stall still blows past the 100ms bound (local best ~= 5-30ms).
    stall_runs = [await _measure_max_stall_ms() for _ in range(3)]
    assert stall_runs and min(stall_runs) < 100.0, stall_runs
    emitted = await storage.ledger.list_output_events("web:huge")
    step_ev = next(
        e for e in emitted if e.kind == "step" and e.payload.get("tools")
    )
    encoded = json.dumps(dict(step_ev.payload)).encode("utf-8")
    assert len(encoded) <= 48 * 1024, len(encoded)
    tools = step_ev.payload["tools"]
    assert len(tools) == 6
    for t in tools:
        assert len(t["args"].encode("utf-8")) <= 2048
        assert len(t["output"].encode("utf-8")) <= 2048
    assert tools[0]["total_output_chars"] == len(huge)
    assert _FAKE_SK not in encoded.decode("utf-8")
    await storage.close()


def _count_unified(before: str, after: str) -> tuple[int, int]:
    added = 0
    removed = 0
    for line in difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile="a/x",
        tofile="b/x",
        n=3,
    ):
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return added, removed


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("", ""),
        ("", "new file\nline2\n"),
        ("a\r\nb\r\n", "a\r\nc\r\n"),
        ("no newline", "changed no newline"),
        ("你好\n世界\n", "你好\n可达鸭\n世界\n"),
        (
            "\n".join(f"line {i}" for i in range(150)) + "\n",
            "\n".join(f"changed {i}" for i in range(160)) + "\n",
        ),
    ])
def test_edit_diff_stats_exactness_and_truncation(
    tmp_path: Path, before: str, after: str
) -> None:
    target = tmp_path / "sample.txt"
    meta = _edit_metadata(target, before, after)
    exp_add, exp_del = _count_unified(before, after)
    assert meta["added_lines"] == exp_add
    assert meta["removed_lines"] == exp_del
    assert meta["stats_truncated"] is False
    full_diff = "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{target.name}",
            tofile=f"b/{target.name}",
            n=3,
        )
    )
    assert len(full_diff.splitlines()) > 200 or meta["diff"] == full_diff
    if len(full_diff.splitlines()) > 200:
        assert meta["diff_truncated"] is True


def test_edit_write_batch_attach_metadata_and_large_file_guard(
    tmp_path: Path,
) -> None:
    target = tmp_path / "batch.txt"
    before = "alpha\nbeta\n"
    after = "one\ntwo\nthree\n"
    target.write_text(after, encoding="utf-8")
    meta = _edit_metadata(target, before, after)
    assert (meta["added_lines"], meta["removed_lines"]) == (3, 2)

    big_text = "x = 1\n" * 50_000
    # Pure metadata guard path, ~7us locally: best-of-3 keeps the 100ms bound
    # (a full 50k-line diff would take ~1s) while ignoring a single CI pause.
    timings: list[float] = []
    for _ in range(3):
        t0 = time.perf_counter()
        guarded = _edit_metadata(target, big_text, big_text + "y = 2\n")
        timings.append(time.perf_counter() - t0)
    assert min(timings) < 0.1, timings
    assert guarded["stats_truncated"] is True
    assert guarded["diff"] == "" and guarded["diff_truncated"] is True

    binary = _edit_metadata(target, None, "text")
    assert binary["stats_truncated"] is True


class _DispatchFlowProvider:
    def __init__(self, message: str) -> None:
        self.message = message
        self.sent = False

    async def complete(
        self, request: CandidateRequest, *, attempt: int, cancel: asyncio.Event
    ) -> ModelResponse:
        del attempt, cancel
        sys_p = request.messages[0].content or ""
        tool_msgs = [m for m in request.messages if m.role == "tool"]
        if sys_p.strip() == "coder":
            if not tool_msgs:
                return ModelResponse(
                    tool_calls=(
                        ToolCall(
                            "rep_1",
                            "report_task",
                            json.dumps(
                                {
                                    "status": "done",
                                    "summary": f"implemented {_FAKE_GHP}",
                                }
                            ),
                        ),
                    ),
                    finish_reason=FinishReason.TOOL_CALLS,
                )
            return ModelResponse(content="ack", finish_reason=FinishReason.STOP)
        if not self.sent:
            self.sent = True
            args = {
                "specialist": "coder",
                "message": self.message,
                "files": ["src/nika/runtime/events.py", "src/nika/steps.js"],
                "constraints": "Do not leak secrets",
                "acceptance": "All tests green rc=0",
                "wait": True,
            }
            return ModelResponse(
                tool_calls=(
                    ToolCall(
                        "call_dispatch_42",
                        "message_peer",
                        json.dumps(args),
                        operation_id="op_dispatch_42",
                    ),
                ),
                finish_reason=FinishReason.TOOL_CALLS,
            )
        return ModelResponse(content="done", finish_reason=FinishReason.STOP)


async def test_dispatch_full_brief_endpoint_and_exact_parent_recovery(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "disp.db")
    runtime = NikaToolRuntime()
    long_goal = ("Implement structured cards with full detail. " * 100).strip()
    assert len(long_goal) > 4000
    provider = _DispatchFlowProvider(long_goal)
    packs = make_minimal_packs(SpecialistId.MAIN, SpecialistId.CODER)
    from dataclasses import replace

    packs[SpecialistId.CODER] = replace(
        packs[SpecialistId.CODER], tools=frozenset({"report_task"})
    )
    deps = make_scheduler_deps(storage, provider, runtime, packs=packs)
    sched = NikaScheduler(deps)
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=sched,
                allowlist=frozenset(),
                transport=RecordedFeishuTransport(),
            ),
            auth=auth,
            scheduler=sched,
            ledger=storage.ledger,
            event_bus=deps.event_bus,
        )
    )
    try:
        parent_tid = await sched.ingest(
            IngressEnvelope(
                event_id="ev_parent",
                source=IngressSource.WEB,
                thread_key="web:disp",
                prompt="delegate",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
        tasks = await storage.ledger.list_tasks_for_thread("web:disp")
        child = next(t for t in tasks if t.task_id != parent_tid)
        assert child.parent_task_id == parent_tid
        assert child.status == TaskStatus.DONE

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test.local",
        ) as client:
            detail_url = f"/api/threads/web:disp/tasks/{child.task_id}"
            assert (await client.get(detail_url)).status_code == 401
            client.cookies.set(
                "nika_session", auth.login("127.0.0.1", "pw").token
            )
            wrong = await client.get(
                f"/api/threads/web:other/tasks/{child.task_id}"
            )
            assert wrong.status_code == 404

            hist = (
                await client.get("/api/threads/web:disp/history?compact=1")
            ).json()
            turn = next(
                t for t in hist["turns"] if t["task_id"] == child.task_id
            )
            assert turn["prompt_truncated"] is True
            assert turn["dispatch"]["truncated"] is True
            assert len(turn["dispatch"]["goal"]) <= 810
            assert turn["parent_task_id"] == parent_tid
            assert turn["origin_call_id"] == child.origin_call_id
            assert turn["report_status"] == "done"
            _assert_no_secrets(turn["summary_preview"])

            detail = await client.get(detail_url)
            assert detail.status_code == 200
            body = detail.json()
            d = body["dispatch"]
            assert d["goal"] == long_goal
            assert d["files"] == ["src/nika/runtime/events.py", "src/nika/steps.js"]
            assert d["constraints"] == "Do not leak secrets"
            assert d["acceptance"] == "All tests green rc=0"
            assert d["mode"] == "sync"
            assert d["truncated"] is False
            assert d["source"] == "tool_call"
            assert body["origin_call_id"] == child.origin_call_id
            assert body["parent_task_id"] == parent_tid
            _assert_no_secrets(body["summary"])
    finally:
        await sched.close()
        await storage.close()


async def test_compact_history_retry_step_merges_settled_tools(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "retry.db")
    assert storage.ledger is not None
    from nika.runtime.events import OutputEventBus

    bus = OutputEventBus(storage.ledger)
    settled_tools = [
        {
            "index": 0,
            "call_id": "c1",
            "name": "bash",
            "args": "{}",
            "output": "ok",
            "done": True,
            "is_error": False,
        }
    ]
    await bus.emit(
        thread_key="web:retry",
        task_id="t1",
        session_id="s1",
        specialist="main",
        kind="step",
        payload={"step": 1, "status": "running"},
    )
    await bus.emit(
        thread_key="web:retry",
        task_id="t1",
        session_id="s1",
        specialist="main",
        kind="step",
        payload={"step": 1, "tools": settled_tools},
    )
    await bus.emit(
        thread_key="web:retry",
        task_id="t1",
        session_id="s1",
        specialist="main",
        kind="step",
        payload={"step": 1, "status": "retry", "attempt": 2},
    )
    raw = await storage.ledger.list_output_events("web:retry")
    compact = compact_history_events(raw)
    step_events = [
        e
        for e in compact
        if e.kind == "step" and e.payload.get("step") == 1
    ]
    assert len(step_events) == 1
    assert step_events[0].payload["status"] == "retry"
    assert step_events[0].payload["tools"] == settled_tools
    await storage.close()


def test_dispatch_tail_parse_and_clip_utf8_boundaries() -> None:
    req = PeerMessageRequest(
        specialist=SpecialistId.EVAL,
        message="检查边界",
        files=("a.py", "b.py"),
        constraints="只读",
        acceptance="退出码 0",
        wait=False,
    )
    parsed = parse_dispatch_prompt(req.render_prompt())
    assert parsed == {
        "goal": "检查边界",
        "files": ["a.py", "b.py"],
        "constraints": "只读",
        "acceptance": "退出码 0",
    }
    prev = dispatch_preview(req)
    assert prev["mode"] == "async" and prev["truncated"] is False
    cjk = "可达鸭🦆" * 5000
    clipped, trunc, total = _clip(cjk, 8192)
    assert trunc is True and total == len(cjk)
    assert len(clipped.encode("utf-8")) <= 8192
    assert "\ufffd" not in clipped


def test_redaction_hyphenated_headers_s3_urls_and_cli_tokens() -> None:
    hf_tok = "hf_" + "H" * 36
    pypi_tok = "pypi-" + "P" * 34
    npm_tok = "npm_" + "N" * 36
    s3_sig = "9f86d081884c7d659a2feaa0c55ad015a1b2c3d4e5f60718293a4b5c6d7e8f90"
    s3_cred = _FAKE_AKIA + "/20261210/us-east-1/s3/aws4_request"
    s3_sec = "FwoGZXIvYXdzEBYaDExampleSecurityToken1234567890"
    samples = [
        "X-Api-Key: livekey_abcdef1234567890",
        "Proxy-Authorization: Basic dXNlcjpwYXNzd29yZA==",
        "x-auth-token: authtok_abcdef1234567890",
        f"x-amz-security-token: {s3_sec}",
        '{"x-api-key": "hyphen-json-secret-12345"}',
        (
            "https://s3.amazonaws.com/b/k?"
            f"X-Amz-Signature={s3_sig}&X-Amz-Credential={s3_cred}"
            f"&X-Amz-Security-Token={s3_sec}"
        ),
        "https://example.com/cb?sig=sigval123456&signature=sigval654321",
        f"tokens {hf_tok} {pypi_tok} {npm_tok}",
    ]
    needles = [
        "livekey_abcdef1234567890",
        "dXNlcjpwYXNzd29yZA==",
        "authtok_abcdef1234567890",
        "hyphen-json-secret-12345",
        s3_sig,
        s3_cred,
        s3_sec,
        "sigval123456",
        "sigval654321",
        hf_tok,
        pypi_tok,
        npm_tok,
    ]
    for sample in samples:
        once = redact_display_text(sample)
        assert redact_display_text(once) == once
        for needle in needles:
            assert needle not in once, (needle, once)


async def test_edit_diff_9900_lines_stalls_event_loop_under_100ms(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "big.py"
    runtime = NikaToolRuntime()
    register_workspace_tools(runtime, WorkspaceMount(roots=(ws,)))

    async def _measure_stall(coro: Any) -> tuple[Any, float]:
        stalls: list[float] = []
        stop = asyncio.Event()

        async def _heartbeat() -> None:
            last = time.perf_counter()
            while not stop.is_set():
                await asyncio.sleep(0.001)
                now = time.perf_counter()
                stalls.append((now - last) * 1000)
                last = now

        hb = asyncio.create_task(_heartbeat())
        await asyncio.sleep(0.003)
        t0 = time.perf_counter()
        try:
            res = await coro
        finally:
            stop.set()
            await hb
        elapsed_ms = (time.perf_counter() - t0) * 1000
        worst = max(stalls) if stalls else elapsed_ms
        return res, worst

    # 9,900-line input: fast guard path, stats_truncated=True.
    big_before = "".join(
        f"def fn_{i % 7}_{i}: return {i % 11}\n" for i in range(9900)
    )
    big_after = "".join(
        f"def fn_{i % 7}_{i}: return {(i + 3) % 11}\n" for i in range(9900)
    )
    # Best-of-3: a loaded runner parks one big heartbeat gap (CI measured 229ms
    # on a single run) while a real regression diffs 9900 lines on the event
    # loop in *every* round. Local best-of-3 ~= 2-3ms, so the 100ms bound still
    # rejects any ~50x-or-worse regression.
    stall_runs: list[float] = []
    for _ in range(3):
        target.write_text(big_before, encoding="utf-8")
        res_big, stall_big = await _measure_stall(
            runtime.invoke_direct(
                "write", {"path": str(target), "content": big_after}
            )
        )
        stall_runs.append(stall_big)
    assert res_big.is_error is False
    meta_big = res_big.structured["edit"]
    assert meta_big["stats_truncated"] is True
    assert meta_big["diff"] == "" and meta_big["diff_truncated"] is True
    assert min(stall_runs) < 100.0, stall_runs

    # 1,999-line worst-case diff just under the cap must also stay <100ms.
    mid_before = "".join(
        f"def fn_{i % 7}_{i}: return {i % 11}\n" for i in range(1999)
    )
    mid_after = "".join(
        f"def fn_{i % 7}_{i}: return {(i + 5) % 11}\n" for i in range(1999)
    )
    mid_runs: list[float] = []
    for _ in range(3):
        target.write_text(mid_before, encoding="utf-8")
        res_mid, stall_mid = await _measure_stall(
            runtime.invoke_direct(
                "write", {"path": str(target), "content": mid_after}
            )
        )
        mid_runs.append(stall_mid)
    assert res_mid.is_error is False
    meta_mid = res_mid.structured["edit"]
    assert meta_mid["stats_truncated"] is False
    assert meta_mid["diff_truncated"] is True
    assert min(mid_runs) < 100.0, mid_runs


def test_redaction_false_positive_corpus_preserves_code_and_json() -> None:
    from nika.error_view import redact_display_text

    benign = [
        '{"max_tokens": 8192, "input_tokens": 1200}',
        "const ghp_update_interval_ms = 5000;",
        "NIKA_HOME=/root/.nika",
        "OPENAI_BASE_URL=https://api.example.com/v1",
        "AWS_REGION=us-east-1",
        'cache_key = "user:123"',
        "is_private = False",
        "def hash_password(password: str) -> str:",
        "def check(secret: str | None, token: bytes) -> bool:",
        "tokenizer = AutoTokenizer.from_pretrained(model)",
        "akia" + "1234567890" + "abcdef is lowercase hex, not an AWS key",
        "NIKA_CUSTOM_KEY=not_a_real_secret",
        "TLS_PRIVATE=false",
    ]
    for sample in benign:
        assert redact_display_text(sample) == sample, sample
    decoded = json.loads(redact_display_text(benign[0]))
    assert decoded == {"max_tokens": 8192, "input_tokens": 1200}

    secrets = [
        ("sk-" + "a1" * 20, "sk-"),
        ("ghp_" + "A1" * 18, "ghp_"),
        ("gho_" + "B2" * 18, "gho_"),
        ("AKIA" + "Z" * 16, "AKIA"),
        ("Bearer " + "x" * 24, "Bearer"),
        ("OPENAI_API_KEY=sk-" + "k" * 24, "OPENAI_API_KEY"),
        ("CUSTOM_SERVICE_ACCESS_TOKEN=mg-" + "t" * 24, "CUSTOM_SERVICE_ACCESS_TOKEN"),
        ("https://x.example/cb?api_key=secretval123&ok=1", "api_key="),
        ("https://x.example/cb?token=tokval123&ok=1", "token="),
    ]
    for raw, kind in secrets:
        red = redact_display_text(raw)
        val = raw.split("=", 1)[-1].split("&", 1)[0].split(" ", 1)[-1]
        assert val not in red, (kind, red)


def test_nika_own_python_sources_are_not_mangled_by_redaction() -> None:
    from nika.error_view import redact_display_text

    root = Path(__file__).resolve().parents[1] / "src" / "nika"
    corrupted: list[str] = []
    for py in sorted(root.glob("*.py")):
        src = py.read_text(encoding="utf-8")
        if "[REDACTED]" in src:
            continue
        red = redact_display_text(src)
        if red != src:
            for idx, (a, b) in enumerate(
                zip(src.splitlines(), red.splitlines(), strict=False), 1
            ):
                if a != b:
                    corrupted.append(f"{py.name}:{idx}: {a} -> {b}")
    assert corrupted == [], corrupted[:10]


def test_sk_redaction_tiers_spare_hyphenated_prose_and_mask_embedded_keys() -> None:
    from nika import redaction as search_redaction

    prose = (
        "Render a <=2KB task-scoped snapshot from authorized active atoms.",
        "session-scoped and repo-scoped caches stay disk-backed",
        "risk-based desk-check mask-scoped flask-based whisk-away",
        "ta" + "sk-" + "scoped-snapshot keeps hyphenated prose intact",
                "ri" + "sk-" + "based-model-v2 and "
        "di" + "sk-" + "backed-store-v1 stay readable",
    )
    for sample in prose:
        assert redact_secrets(sample) == sample, sample
        assert search_redaction.redact_secrets(sample) == sample, sample

    fake_sk = "sk-" + "fakesecret1_" + "a" * 24
    fake_ghp = "ghp_" + "FakeToken" + "2" * 24
    fake_pat = "github_pat_" + "FakePat" + "3" * 20
    fake_xox = "xoxb-" + "1234567890-" + "4" * 20
    positives = (
        # High-confidence key embedded directly in text without a delimiter.
        "A" * 8170 + fake_sk,
        "logprefix" + fake_sk + "logsuffix",
        # Lowercase-only sk- body >=12 chars at a real token boundary.
        "key: " + "sk-" + "shortlowervalue",
        # Delimited credentials across other token families.
        f'OPENAI_API_KEY="{fake_sk}"',
        f"--token={fake_ghp}",
        f"({fake_pat})",
        f"['{fake_xox}']",
        f'{{"pat":"{fake_pat}"}}',
        f"https://user:{fake_ghp}@example.invalid/repo",
        f"https://api.example.invalid/v1?api_key={fake_sk}&ok=1",
        f"Authorization: Bearer {fake_sk}",
    )
    for sample in positives:
        red = redact_secrets(sample)
        sred = search_redaction.redact_secrets(sample)
        assert "[REDACTED]" in red, sample
        assert "[REDACTED]" in sred, sample
        for fake in (fake_sk, fake_ghp, fake_pat, fake_xox):
            if fake in sample:
                assert fake not in red, sample
                assert fake not in sred, sample
    # error_view's shorter {6,} sk- tier still masks short standalone tokens.
    short_fake = "sk-" + "1234567890"
    assert short_fake not in redact_secrets("key: " + short_fake)


def test_clip_preview_redacts_before_slicing_at_cut_boundary() -> None:
    from nika.runtime.dispatch_view import _clip_preview

    body = (
        "Config below:\n"
        + ("padding line\n" * 59)
        + '{"apiKey": "c38f91a2b4e54d709f1a2b3c4d5e6f7a"}'
    )
    clipped, trunc = _clip_preview(body, 800)
    assert trunc is True
    assert "c38f91a" not in clipped
    assert '"apiKey": "[REDACTED]"' in clipped or '"apiKey":' in clipped

    sk_body = "Use key sk-" + "z" * 40
    sk_body = "x" * 793 + sk_body
    sk_clip, _ = _clip_preview(sk_body, 800)
    assert "sk-zzzz" not in sk_clip


def test_parse_dispatch_prompt_preserves_inline_headers_in_goal() -> None:
    from nika.contracts import PeerMessageRequest
    from nika.runtime.dispatch_view import parse_dispatch_prompt

    goal = (
        "请审查下面的结构：\n\n[Files]\n只是说明文字不是列表\n\n"
        "[Acceptance]\n目标里提到的验收字样\n继续正文"
    )
    req = PeerMessageRequest(
        specialist=SpecialistId.CODER,
        message=goal,
        files=("src/a.py",),
        constraints="只读",
        acceptance="pytest 全绿",
    )
    parsed = parse_dispatch_prompt(req.render_prompt())
    assert parsed["goal"] == goal
    assert parsed["files"] == ["src/a.py"]
    assert parsed["constraints"] == "只读"
    assert parsed["acceptance"] == "pytest 全绿"


def test_over_2000_line_file_edit_computes_exact_stats(tmp_path: Path) -> None:
    from nika.workspace.workspace import _edit_metadata

    before = "".join(f"line_{i} = {i}\n" for i in range(2600))
    after_lines = [
        f"edited_{i} = {i}\n" if i % 10 == 0 else f"line_{i} = {i}\n"
        for i in range(2600)
    ]
    after_lines.append("appended_tail\n")
    after = "".join(after_lines)
    meta = _edit_metadata(tmp_path / "big.py", before, after)
    assert meta["stats_truncated"] is False
    assert meta["diff_truncated"] is True
    assert (meta["added_lines"], meta["removed_lines"]) == (
        _count_unified(before, after)
    )
    assert (meta["added_lines"], meta["removed_lines"]) == (261, 260)


async def test_dispatch_detail_uses_persisted_brief_without_surface_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from nika.im.feishu import FeishuAdapter, RecordedFeishuTransport
    from nika.web.auth import SingleUserAuth
    from nika.web.http_app import HttpDaemonDeps, create_http_app
    from tests.support import build_ledger_store, make_scheduler_deps

    storage = build_ledger_store(tmp_path / "persist.db")
    provider = _DispatchFlowProvider("审计 src/nika/runtime/events.py")
    deps = make_scheduler_deps(storage, provider, NikaToolRuntime())
    sched = NikaScheduler(deps)
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=sched,
                allowlist=frozenset(),
                transport=RecordedFeishuTransport(),
            ),
            auth=auth,
            scheduler=sched,
            ledger=storage.ledger,
            event_bus=deps.event_bus,
        )
    )
    tk = "web:persist_dispatch"
    try:
        t_main = await sched.ingest(
            IngressEnvelope(
                event_id="ev_pd_1",
                source=IngressSource.WEB,
                thread_key=tk,
                prompt="派单给 coder",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await asyncio.wait_for(sched.drain(), timeout=5)
        tasks = await storage.ledger.list_tasks_for_thread(tk)
        dispatch = next(t for t in tasks if t.kind == TaskKind.DISPATCH)
        # Pretend the parent session was compacted / load_surface is unusable.
        async def _forbid_surface(*_a: object, **_k: object) -> object:
            raise AssertionError("load_surface must not be called")

        monkeypatch.setattr(storage.store, "load_surface", _forbid_surface)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test.local",
        ) as client:
            client.cookies.set(
                "nika_session", auth.login("127.0.0.1", "pw").token
            )
            r = await client.get(f"/api/threads/{tk}/tasks/{dispatch.task_id}")
            assert r.status_code == 200
            d = r.json()["dispatch"]
            assert d["goal"] == "审计 src/nika/runtime/events.py"
            assert d["files"] == ["src/nika/runtime/events.py", "src/nika/steps.js"]
            assert d["constraints"] == "Do not leak secrets"
            assert d["source"] == "tool_call"

            h = await client.get(f"/api/threads/{tk}/history")
            assert h.status_code == 200
            for compact in (False, True):
                hc = await client.get(
                    f"/api/threads/{tk}/history?compact={'1' if compact else '0'}"
                )
                d_turn = next(
                    t
                    for t in hc.json()["turns"]
                    if t["task_id"] == dispatch.task_id
                )
                assert d_turn["sender_specialist"] == "main"
                assert d_turn["dispatch"]["goal"] == "审计 src/nika/runtime/events.py"
        assert t_main
    finally:
        await sched.close()
        await storage.close()


def test_redaction_preserves_string_prefixes_and_non_secret_patterns() -> None:
    from nika.error_view import redact_display_text

    # Synthetic-only fixtures: never real credentials.
    assert (
        redact_display_text('AUTH_TOKEN = "fictional-token-value-0001"')
        == 'AUTH_TOKEN = "[REDACTED]"'
    )
    assert (
        redact_display_text('AUTH_TOKEN = r"fictional-token-value-0002"')
        == 'AUTH_TOKEN = r"[REDACTED]"'
    )
    assert (
        redact_display_text('api_key: "fictional-key-value-0003"')
        == 'api_key: "[REDACTED]"'
    )
    assert (
        redact_display_text("https://example.test/cb?token=fictional-query-0004")
        == "https://example.test/cb?token=[REDACTED]"
    )

    route_pattern = "_CHAT_ROUTE_PATTERN = r\"route[\\s:'\\\"]*chat_completions\\b\""
    assert redact_display_text(route_pattern) == route_pattern
    interpolated = 'WELCOME_TOKEN = f"hello-{user_id}"'
    assert redact_display_text(interpolated) == interpolated
    assert redact_display_text("max_tokens = 4096") == "max_tokens = 4096"
