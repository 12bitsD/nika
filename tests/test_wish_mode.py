"""Unit and end-to-end tests for `/wish` Mode architecture and harness."""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from nextloop import (
    CandidateRequest,
    FinishReason,
    InMemoryEventStore,
    LoopConfig,
    Message,
    ModelResponse,
    ModelUsage,
    OpenAIProvider,
    ToolCall,
)

from nika.config import ModelEntry, ProviderEntry
from nika.contracts import (
    IngressEnvelope,
    OutputEvent,
    ReplyKind,
    ReplyTarget,
    SpecialistId,
    TaskStatus,
)
from nika.db import NikaLedger
from nika.delivery import SchedulerDeps
from nika.events import OutputEventBus
from nika.feishu_commands import HELP_TEXT, handle_feishu_slash_command
from nika.models import RoutingModelProvider
from nika.packs import SpecialistPack
from nika.scheduler import NikaScheduler
from nika.tools import NikaToolRuntime
from nika.wish_gates import (
    WishToolScope,
    build_wish_tool_registry,
    run_verify_gate,
)
from nika.wish_harness import (
    SlidingGateContextProvider,
    WishMeter,
    close_tiered_provider,
    fold_superseded_gate_messages,
    tier_provider,
)
from nika.wish_mode import WishWorkflowConfig, WishWorkflowRunner
from nika.wish_prompts import (
    WISH_USAGE_TEXT,
    is_wish_prompt,
    parse_wish_request,
)
from nika.workspace import apply_batch_edit

REPO_ROOT = Path(__file__).resolve().parent.parent
_STATIC = (REPO_ROOT / "src" / "nika" / "static").as_posix() + "/"


def _resp(
    content: str = "",
    *,
    tool_calls: tuple[ToolCall, ...] = (),
    in_tok: int = 100,
    out_tok: int = 40,
) -> ModelResponse:
    return ModelResponse(
        content=content,
        tool_calls=tool_calls,
        finish_reason=(
            FinishReason.TOOL_CALLS if tool_calls else FinishReason.STOP
        ),
        usage=ModelUsage(input_tokens=in_tok, output_tokens=out_tok),
    )


# ---------------------------------------------------------------------------
# 1. Adaptive Reasoning-Tiering & SlidingGateContextProvider
# ---------------------------------------------------------------------------


async def test_reasoning_tier_overlays_openai_params_keep_base() -> None:
    base_openai = OpenAIProvider(
        model_id="kimi-k3.1-pro",
        base_url="http://127.0.0.1:9999/v1",
        api_key="dummy",
        default_parameters={"temperature": 1},
    )
    router = RoutingModelProvider(
        models={
            "fast": ModelEntry(
                alias="fast", provider="main", model_id="kimi-k3.1-pro"
            )
        },
        backends={"fast": base_openai},
        providers={
            "main": ProviderEntry(
                name="main",
                protocol="openai",
                base_url="http://127.0.0.1:9999/v1",
                api_key_env="DUMMY",
            )
        },
        model_alias="fast",
    )

    off_p, owns_off = tier_provider(router, "off")
    low_p, owns_low = tier_provider(router, "low")
    def_p, owns_def = tier_provider(router, "default")

    assert owns_off and owns_low and not owns_def
    assert def_p is router
    assert isinstance(off_p, RoutingModelProvider)
    assert isinstance(low_p, RoutingModelProvider)
    assert off_p._extra_parameters["thinking"] == {"type": "disabled"}
    assert low_p._extra_parameters["reasoning_effort"] == "low"
    assert router._extra_parameters == {}
    assert base_openai.default_parameters == {"temperature": 1}

    await close_tiered_provider(off_p, owns_overlay=owns_off)
    await close_tiered_provider(low_p, owns_overlay=owns_low)
    await router.close()


def test_fold_superseded_gate_messages_keeps_only_latest_gate_output() -> None:
    msgs = (
        Message(role="user", content="fix bug"),
        Message(
            role="assistant",
            content="",
            tool_calls=(ToolCall("c_read", "read", '{"path":"a.py"}'),),
        ),
        Message(
            role="tool", content="L1: important code", tool_call_id="c_read"
        ),
        Message(
            role="assistant",
            content="",
            tool_calls=(ToolCall("c_g1", "verify_gate", '{"files":["a.py"]}'),),
        ),
        Message(role="tool", content="OLD FAIL TRACE 1", tool_call_id="c_g1"),
        Message(
            role="assistant",
            content="",
            tool_calls=(ToolCall("c_g2", "bash", '{"command":"pytest"}'),),
        ),
        Message(role="tool", content="OLD FAIL TRACE 2", tool_call_id="c_g2"),
        Message(
            role="assistant",
            content="",
            tool_calls=(ToolCall("c_g3", "verify_gate", '{"files":["a.py"]}'),),
        ),
        Message(role="tool", content="LATEST TRACE 3", tool_call_id="c_g3"),
    )
    folded = fold_superseded_gate_messages(msgs)
    assert folded[2].content == "L1: important code"
    assert "superseded" in (folded[4].content or "")
    assert "superseded" in (folded[6].content or "")
    assert folded[8].content == "LATEST TRACE 3"


async def test_sliding_gate_provider_folds_and_meters_usage() -> None:
    seen_msgs: list[tuple[Message, ...]] = []

    class _CapProvider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            seen_msgs.append(request.messages)
            return _resp("ok", in_tok=321, out_tok=54)

    meter = WishMeter()
    wrapped = SlidingGateContextProvider(_CapProvider(), meter)
    req = CandidateRequest(
        session_id="s1",
        turn=1,
        step=2,
        messages=(
            Message(
                role="assistant",
                content="",
                tool_calls=(ToolCall("g1", "verify_gate", "{}"),),
            ),
            Message(role="tool", content="stale-1", tool_call_id="g1"),
            Message(
                role="assistant",
                content="",
                tool_calls=(ToolCall("g2", "verify_gate", "{}"),),
            ),
            Message(role="tool", content="fresh-2", tool_call_id="g2"),
        ),
        tools=(),
    )
    await wrapped.complete(req, attempt=1, cancel=asyncio.Event())
    assert meter.calls == 1
    assert meter.input_tokens == 321
    assert meter.output_tokens == 54
    assert "superseded" in (seen_msgs[0][1].content or "")
    assert seen_msgs[0][3].content == "fresh-2"


# ---------------------------------------------------------------------------
# 2. Atomic batch_edit, Disjoint Write Airlock, and Non-Short-Circuit Gate
# ---------------------------------------------------------------------------


def test_apply_batch_edit_is_atomic_on_error(tmp_path: Path) -> None:
    target = tmp_path / "mod.py"
    target.write_text("a = 1\nb = 2\n", encoding="utf-8")

    bad = apply_batch_edit(
        target,
        [
            {"old_text": "a = 1", "new_text": "a = 10"},
            {"old_text": "missing = 9", "new_text": "missing = 0"},
        ],
    )
    assert bad.is_error
    assert target.read_text(encoding="utf-8") == "a = 1\nb = 2\n"

    ok = apply_batch_edit(
        target,
        [
            {"old_text": "a = 1", "new_text": "a = 10"},
            {"old_text": "b = 2", "new_text": "b = 20"},
        ],
    )
    assert not ok.is_error
    assert target.read_text(encoding="utf-8") == "a = 10\nb = 20\n"


async def test_wish_tool_registry_enforces_disjoint_write_airlock(
    tmp_path: Path,
) -> None:
    f1 = (tmp_path / "a.py").resolve()
    f2 = (tmp_path / "b.py").resolve()
    f1.write_text("x = 1\n", encoding="utf-8")
    f2.write_text("y = 2\n", encoding="utf-8")
    reg = build_wish_tool_registry(
        tmp_path,
        WishToolScope(allow_write=True, allowed_write_paths=frozenset({f1})),
    )

    ok_res = await reg.execute(
        ToolCall("c1", "batch_edit", "{}"),
        {"path": "a.py", "edits": [{"old_text": "x = 1", "new_text": "x = 9"}]},
        session_id="w1",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert not ok_res.is_error  # type: ignore[union-attr]
    assert f1.read_text(encoding="utf-8") == "x = 9\n"

    bad_res = await reg.execute(
        ToolCall("c2", "edit", "{}"),
        {"path": "b.py", "old_text": "y = 2", "new_text": "y = 9"},
        session_id="w1",
        turn=1,
        step=2,
        cancel=asyncio.Event(),
    )
    assert bad_res.is_error  # type: ignore[union-attr]
    assert "airlock" in bad_res.content  # type: ignore[union-attr]
    assert f2.read_text(encoding="utf-8") == "y = 2\n"


def test_run_verify_gate_auto_fixes_ruff_and_does_not_short_circuit(
    tmp_path: Path,
) -> None:
    src = tmp_path / "calc.py"
    src.write_text(
        "import os\n\ndef add(a: int, b: int) -> int:\n    return 'wrong'\n",
        encoding="utf-8",
    )
    tst = tmp_path / "test_calc.py"
    tst.write_text(
        "from calc import add\n\ndef test_add() -> None:\n    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    rep = run_verify_gate(
        tmp_path, files=["calc.py"], test_files=["test_calc.py"], worker_tag="t"
    )
    assert not rep.passed
    # Unused `import os` auto-fixed by ruff --fix without failing RUFF
    assert "import os" not in src.read_text(encoding="utf-8")
    # Non-short-circuiting: BOTH pytest and mypy failures appear together!
    assert "PYTEST:" in rep.summary
    assert "MYPY:" in rep.summary


# ---------------------------------------------------------------------------
# 3. Intent Parsing & All 3 End-to-End `/wish` Workflows
# ---------------------------------------------------------------------------


def test_wish_prompt_detection_and_domain_routing(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("def f() -> int:\n    return 1\n")
    (tmp_path / "draft.md").write_text("# Draft\nBody\n")

    assert is_wish_prompt("/wish")
    assert is_wish_prompt("  /wish review app.py")
    assert not is_wish_prompt("/wishlist foo")
    assert not is_wish_prompt("normal chat")

    r_audit = parse_wish_request(
        "/wish 深度 review app.py", workspace_root=tmp_path
    )
    assert r_audit.domain == "code_audit"
    assert r_audit.target_files == ("app.py",)

    r_perf = parse_wish_request(
        "/wish 优化性能和重构 app.py", workspace_root=tmp_path
    )
    assert r_perf.domain == "code_perf"

    r_doc = parse_wish_request(
        "/wish 把 draft.md 改写好一点", workspace_root=tmp_path
    )
    assert r_doc.domain == "doc_polish"
    assert "# Draft" in r_doc.inline_doc

    r_gen = parse_wish_request("/wish 设计高可用消息队列架构", workspace_root=tmp_path)
    assert r_gen.domain == "general"


async def test_wish_code_workflow_end_to_end_with_batch_edit_and_verify_gate(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    mod = tmp_path / "src" / "math_ops.py"
    mod.write_text("def add(a: int, b: int) -> int:\n    return a - b\n")

    class _ScriptedCodeProvider:
        def __init__(self) -> None:
            self.coder_step = 0

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            sid = request.session_id
            if sid.endswith(":planner"):
                return _resp(
                    json.dumps(
                        {
                            "north_star": "Zero arithmetic bugs",
                            "shards": [
                                {
                                    "file": "src/math_ops.py",
                                    "extreme_lens": "arithmetic invariants",
                                    "verify_rule": "pytest PoC",
                                }
                            ],
                        }
                    )
                )
            if ":wk" in sid:
                return _resp(
                    "H1 | src/math_ops.py:2:add | returns a - b | violates sum"
                )
            if ":ver" in sid:
                return _resp(
                    "## CONFIRMED DEFECTS\nP0 src/math_ops.py:2 add returns a-b"
                )
            if sid.endswith(":roi"):
                return _resp(
                    "## FILE: src/math_ops.py\n"
                    "- P0 L2: change `return a - b` to `return a + b`\n"
                    "## DEFERRED_BACKLOG\n- none\n"
                    'ROI_STATS: {"verified_in": 1, "approved": 1, "deferred": 0}'
                )
            if ":coder" in sid:
                self.coder_step += 1
                if self.coder_step == 1:
                    return _resp(
                        tool_calls=(
                            ToolCall(
                                "be1",
                                "batch_edit",
                                json.dumps(
                                    {
                                        "path": "src/math_ops.py",
                                        "edits": [
                                            {
                                                "old_text": "return a - b",
                                                "new_text": "return a + b",
                                            }
                                        ],
                                    }
                                ),
                            ),
                            ToolCall(
                                "wr1",
                                "write",
                                json.dumps(
                                    {
                                        "path": (
                                            "tests/test_wish_fixes_math_ops.py"
                                        ),
                                        "content": (
                                            "from math_ops import add\n\n"
                                            "def test_add() -> None:\n"
                                            "    assert add(2, 3) == 5\n"
                                        ),
                                    }
                                ),
                            ),
                        )
                    )
                if self.coder_step == 2:
                    return _resp(
                        tool_calls=(
                            ToolCall(
                                "vg1",
                                "verify_gate",
                                json.dumps(
                                    {
                                        "files": ["src/math_ops.py"],
                                        "test_files": [
                                            "tests/test_wish_fixes_math_ops.py"
                                        ],
                                    }
                                ),
                            ),
                        )
                    )
                return _resp("Fixed add() and verified via verify_gate.")
            return _resp("unexpected")

    stages: list[str] = []

    async def _emit(line: str) -> None:
        stages.append(line)

    runner = WishWorkflowRunner(
        _ScriptedCodeProvider(), WishWorkflowConfig(workspace_root=tmp_path)
    )
    outcome = await runner.run(
        "/wish review src/math_ops.py", session_id="s-code", emit_progress=_emit
    )

    assert outcome.domain == "code_audit"
    assert outcome.gate_passed is True
    assert "return a + b" in mod.read_text(encoding="utf-8")
    assert (tmp_path / "tests" / "test_wish_fixes_math_ops.py").is_file()
    assert "PASS" in outcome.final_text
    assert len(stages) >= 6
    assert set(outcome.stage_metrics) >= {
        "0_recon",
        "1_planner",
        "2_hunters_parallel",
        "3_verifiers_parallel",
        "4_main_roi_gate",
        "5_coders_parallel",
        "6_gate_and_polish",
    }


async def test_wish_code_workflow_stage6_conditional_polish_recovers_gate(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    mod = tmp_path / "src" / "math_ops.py"
    mod.write_text("def add(a: int, b: int) -> int:\n    return a - b\n")
    (tmp_path / "tests" / "test_math_ops.py").write_text(
        "from math_ops import add\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n"
    )
    seen_sids: list[str] = []

    class _PolishProvider:
        def __init__(self) -> None:
            self.polish_step = 0

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            sid = request.session_id
            seen_sids.append(sid)
            if sid.endswith(":planner"):
                return _resp(
                    json.dumps(
                        {
                            "north_star": "Fix add()",
                            "shards": [
                                {
                                    "file": "src/math_ops.py",
                                    "extreme_lens": "arithmetic",
                                    "verify_rule": "pytest",
                                }
                            ],
                        }
                    )
                )
            if ":wk" in sid:
                return _resp("H1 | src/math_ops.py:2:add | returns a - b")
            if ":ver" in sid:
                return _resp("## CONFIRMED\nP0 add returns a - b")
            if sid.endswith(":roi"):
                return _resp("## FILE: src/math_ops.py\n- P0 fix return a + b")
            if ":coder" in sid:
                # Coder finishes without fixing bug -> Stage 6 gate fails.
                return _resp("Coder stopped early.")
            if sid.endswith(":polish"):
                self.polish_step += 1
                if self.polish_step == 1:
                    return _resp(
                        tool_calls=(
                            ToolCall(
                                "p1",
                                "batch_edit",
                                json.dumps(
                                    {
                                        "path": "src/math_ops.py",
                                        "edits": [
                                            {
                                                "old_text": "return a - b",
                                                "new_text": "return a + b",
                                            }
                                        ],
                                    }
                                ),
                            ),
                        )
                    )
                return _resp("Polish fixed add().")
            return _resp("ok")

    runner = WishWorkflowRunner(
        _PolishProvider(), WishWorkflowConfig(workspace_root=tmp_path)
    )
    outcome = await runner.run(
        "/wish review src/math_ops.py", session_id="s-pol"
    )
    assert outcome.gate_passed is True
    assert "return a + b" in mod.read_text(encoding="utf-8")
    assert any(sid.endswith(":polish") for sid in seen_sids)


async def test_wish_doc_workflow_triggers_doc_lint_auto_fix() -> None:
    seen_sids: list[str] = []

    class _DocProvider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            sid = request.session_id
            seen_sids.append(sid)
            if sid.endswith(":doc_plan"):
                return _resp(
                    json.dumps(
                        {
                            "axes": [
                                {"id": 1, "name": "结构", "extreme_wish": "100问"},
                                {
                                    "id": 2, "name": "表达",
                                    "extreme_wish": "1000问",
                                },
                                {
                                    "id": 3, "name": "排版",
                                    "extreme_wish": "1000问",
                                },
                            ]
                        }
                    )
                )
            if ":ax" in sid:
                return _resp("P1 去掉裸链接，改用内嵌 [>>](url)")
            if sid.endswith(":doc_roi"):
                return _resp("Top 1: 修复裸链接并精简结构")
            if sid.endswith(":doc_exec"):
                # Bare URL included to verify automatic doc_lint fix!
                return _resp("# 指南\n\n## 核心\n见 https://example.com/spec\n")
            if sid.endswith(":doc_lint_fix"):
                return _resp("# 指南\n\n## 核心\n见规范 [>>](https://example.com/spec)\n")
            return _resp("ok")

    runner = WishWorkflowRunner(_DocProvider())
    outcome = await runner.run(
        "/wish 把这篇文档改写好一点\n\n# 草稿\n详见 https://example.com/spec",
        session_id="s-doc",
    )
    assert outcome.domain == "doc_polish"
    assert outcome.gate_passed is True
    assert "[>>](https://example.com/spec)" in outcome.final_text
    assert any(s.endswith(":doc_lint_fix") for s in seen_sids)


# ---------------------------------------------------------------------------
# 4. Feishu Slash Command, Web Slash Router, and NikaScheduler End-to-End
# ---------------------------------------------------------------------------


async def test_feishu_slash_command_wish_passthrough_and_help() -> None:
    class _DummyScheduler:
        async def apply_control(self, action: Any) -> dict[str, Any]:
            del action
            return {"ok": True}

    assert "/wish" in HELP_TEXT
    usage = await handle_feishu_slash_command(
        "/wish",
        thread_key="feishu:dm:1",
        actor_id="u1",
        scheduler=_DummyScheduler(),
    )
    assert usage == WISH_USAGE_TEXT

    passthrough = await handle_feishu_slash_command(
        "/wish 优化架构方案",
        thread_key="feishu:dm:1",
        actor_id="u1",
        scheduler=_DummyScheduler(),
    )
    assert passthrough is None


def test_web_slash_router_and_palette_support_wish() -> None:
    script = (
        f"import {{ SlashCommandRouter }} from '{_STATIC}slash_commands.js';\n"
        f"import {{ buildSlashDefinitions }} from '{_STATIC}palette_items.js';\n"
        "const notes = [];\n"
        "const values = [];\n"
        "const composer = { setInputValue: (v) => values.push(v), focus: () => {} };\n"
        "const defs = buildSlashDefinitions({ startWish: () => values.push('pal') });\n"
        "const router = new SlashCommandRouter(composer, {\n"
        "  notify: (m) => notes.push(m),\n"
        "  slashCommands: () => defs,\n"
        "});\n"
        "const rEmpty = router.execute('/wish');\n"
        "const rBody = router.execute('/wish 设计高并发架构');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  hasWishDef: defs.some((d) => d.cmd === '/wish'),\n"
        "  rEmpty, rBody, notes, values,\n"
        "}));\n"
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(proc.stdout)
    assert data["hasWishDef"] is True
    assert data["rEmpty"] == "handled"
    assert data["rBody"] is False
    assert "/wish " in data["values"]


async def test_scheduler_routes_wish_prompt_and_settles_with_live_steps(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "nika.db")
    store = InMemoryEventStore()
    runtime = NikaToolRuntime()
    packs = {
        SpecialistId.MAIN: SpecialistPack(
            specialist=SpecialistId.MAIN,
            tools=frozenset(),
            skills=(),
            loop_config=LoopConfig(system_prompt="test main"),
        )
    }
    bus = OutputEventBus(ledger)
    emitted: list[OutputEvent] = []
    sent_feishu: list[str] = []

    class _FakeFeishu:
        async def send_text(self, channel_id: str, text: str) -> str:
            del channel_id
            sent_feishu.append(text)
            return "om_1"

        async def send_card(
            self, channel_id: str, card: Mapping[str, Any]
        ) -> str:
            del channel_id, card
            return "om_card"

        async def update_card(
            self, message_id: str, card: Mapping[str, Any]
        ) -> None:
            del message_id, card

        async def send_image(self, channel_id: str, image_bytes: bytes) -> str:
            del channel_id, image_bytes
            return "om_img"

        async def send_file(
            self, channel_id: str, filename: str, data: bytes
        ) -> str:
            del channel_id, filename, data
            return "om_file"

    class _GenWishProvider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            sid = request.session_id
            if sid.endswith(":gen_plan"):
                return _resp(
                    json.dumps(
                        {
                            "north_star": "100x resilient queue",
                            "axes": [
                                {"id": 1, "name": "容错", "extreme_wish": "100问"},
                                {
                                    "id": 2, "name": "性能",
                                    "extreme_wish": "1000问",
                                },
                                {"id": 3, "name": "落地", "extreme_wish": "100问"},
                            ],
                        }
                    )
                )
            if ":ax" in sid:
                return _resp("- P1 分片队列 + 背压控制")
            if sid.endswith(":gen_synth"):
                return _resp("## 最终架构方案\n采用分片 WAL 队列与背压限流。")
            return _resp("normal-reply")

    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=store,
            provider=_GenWishProvider(),
            runtime=runtime,
            packs=packs,
            feishu_transport=_FakeFeishu(),  # type: ignore[arg-type]
            event_bus=bus,
        )
    )
    try:
        async with bus.subscribe("web:wish-1") as sub:
            tid = await sched.ingest(
                IngressEnvelope(
                    event_id="evt_wish_1",
                    thread_key="web:wish-1",
                    source="web",
                    actor_id="user_1",
                    prompt="/wish 设计高并发异步任务队列架构",
                    reply_target=ReplyTarget(kind=ReplyKind.WEB_ONLY),
                    requested_specialist="main",
                )
            )
            await sched.drain()
            while not sub.empty():
                emitted.append(sub.get_nowait())
        settled = await ledger.get_task(tid)
        assert settled is not None
        assert settled.status == TaskStatus.DONE
        kinds = [str(e.kind) for e in emitted]
        assert "step" in kinds
        assert "final" in kinds
        final_ev = next(e for e in emitted if str(e.kind) == "final")
        final_text = str(final_ev.payload.get("text", ""))
        assert "最终架构方案" in final_text
        assert "`/wish` (`general`)" in final_text
    finally:
        await sched.close()
        await ledger.close()
