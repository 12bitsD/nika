"""Unit and end-to-end tests for `/wish` Mode architecture and harness."""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from nextloop import (
    CandidateRequest,
    FinishReason,
    InMemoryEventStore,
    LoopConfig,
    Message,
    ModelProvider,
    ModelResponse,
    ModelUsage,
    OpenAIProvider,
    ProviderError,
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
    GateCache,
    WishToolScope,
    build_wish_tool_registry,
    run_verify_gate,
    run_verify_gate_async,
)
from nika.wish_harness import (
    SlidingGateContextProvider,
    WishMeter,
    WishRunCtx,
    close_tiered_provider,
    fold_superseded_gate_messages,
    tier_provider,
)
from nika.wish_mode import WishWorkflowConfig, WishWorkflowRunner
from nika.wish_prompts import (
    WISH_USAGE_TEXT,
    clean_workspace_files,
    is_wish_prompt,
    parse_json_slices,
    parse_wish_request,
    split_roi_orders,
    strip_outer_md_fence,
    write_text_atomic,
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


def test_run_verify_gate_readonly_ruff_and_does_not_short_circuit(
    tmp_path: Path,
) -> None:
    src = tmp_path / "calc.py"
    src.write_text(
        "import os\n\ndef add(a: int, b: int) -> int:\n    return 'wrong'\n",
        encoding="utf-8",
    )
    tst = tmp_path / "test_calc.py"
    tst.write_text(
        "from calc import add\n\n\ndef test_add() -> None:\n"
        "    assert add(1, 2) == 3\n",
        encoding="utf-8",
    )
    rep = run_verify_gate(
        tmp_path, files=["calc.py"], test_files=["test_calc.py"], worker_tag="t"
    )
    assert not rep.passed
    # Read-only gate: unused `import os` is reported, never silently rewritten.
    assert "import os" in src.read_text(encoding="utf-8")
    assert "RUFF:" in rep.summary
    # Non-short-circuiting: ruff, pytest and mypy failures appear together!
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


_MATH_PLAN = json.dumps({
    "north_star": "Zero arithmetic bugs",
    "shards": [{
        "file": "src/math_ops.py",
        "extreme_lens": "arithmetic invariants",
        "verify_rule": "pytest PoC",
    }],
})
_FIX_EDIT_ARGS = json.dumps({
    "path": "src/math_ops.py",
    "edits": [{"old_text": "return a - b", "new_text": "return a + b"}],
})
_FIX_TEST_ARGS = json.dumps({
    "path": "tests/test_wish_fixes_math_ops.py",
    "content": (
        "from math_ops import add\n\n\n"
        "def test_add() -> None:\n    assert add(2, 3) == 5\n"
    ),
})
_GATE_ARGS = json.dumps({
    "files": ["src/math_ops.py"],
    "test_files": ["tests/test_wish_fixes_math_ops.py"],
})


class _ScriptedCodeProvider:
    def __init__(self, *, polish_mode: bool = False) -> None:
        self.polish_mode = polish_mode
        self.coder_step = 0
        self.polish_step = 0
        self.seen_sids: list[str] = []

    def _coder_reply(self) -> ModelResponse:
        if self.polish_mode:
            return _resp("Coder stopped early.")
        self.coder_step += 1
        if self.coder_step == 1:
            return _resp(tool_calls=(
                ToolCall("be1", "batch_edit", _FIX_EDIT_ARGS),
                ToolCall("wr1", "write", _FIX_TEST_ARGS),
            ))
        if self.coder_step == 2:
            call = ToolCall("vg1", "verify_gate", _GATE_ARGS)
            return _resp(tool_calls=(call,))
        return _resp("Fixed add() and verified via verify_gate.")

    def _polish_reply(self) -> ModelResponse:
        self.polish_step += 1
        if self.polish_step == 1:
            call = ToolCall("p1", "batch_edit", _FIX_EDIT_ARGS)
            return _resp(tool_calls=(call,))
        return _resp("Polish fixed add().")

    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        del attempt, cancel
        sid = request.session_id
        self.seen_sids.append(sid)
        if sid.endswith(":planner"):
            return _resp(_MATH_PLAN)
        if ":wk" in sid:
            return _resp("H1 | src/math_ops.py:2:add | returns a - b")
        if ":ver" in sid:
            return _resp("## CONFIRMED DEFECTS\nP0 add returns a - b")
        if sid.endswith(":roi"):
            return _resp(
                "## FILE: src/math_ops.py\n- P0 fix return a + b\n"
                "## DEFERRED_BACKLOG\n- none"
            )
        if ":coder" in sid:
            return self._coder_reply()
        if sid.endswith(":polish"):
            return self._polish_reply()
        return _resp("unexpected")


async def test_wish_code_workflow_end_to_end_with_batch_edit_and_verify_gate(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    mod = tmp_path / "src" / "math_ops.py"
    mod.write_text("def add(a: int, b: int) -> int:\n    return a - b\n")
    stages: list[str] = []

    async def _emit(line: str) -> None:
        stages.append(line)

    prov = _ScriptedCodeProvider()
    runner = WishWorkflowRunner(
        prov, WishWorkflowConfig(workspace_root=tmp_path)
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
    # Stage 6 runs one real uncached gate (<2s) and skips Polish recovery.
    assert outcome.stage_metrics["6_gate_and_polish"]["wall_s"] < 2.0
    assert not any(s.endswith(":polish") for s in prov.seen_sids)
    assert set(outcome.stage_metrics) >= {
        "0_recon", "1_planner", "2_hunters_parallel",
        "3_verifiers_parallel", "4_main_roi_gate",
        "5_coders_parallel", "6_gate_and_polish",
    }


async def test_wish_code_workflow_stage6_conditional_polish_recovers_gate(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    mod = tmp_path / "src" / "math_ops.py"
    mod.write_text("def add(a: int, b: int) -> int:\n    return a - b\n")
    (tmp_path / "tests" / "test_math_ops.py").write_text(
        "from math_ops import add\n\n\n"
        "def test_add() -> None:\n    assert add(2, 3) == 5\n"
    )
    prov = _ScriptedCodeProvider(polish_mode=True)
    cfg = WishWorkflowConfig(workspace_root=tmp_path)
    outcome = await WishWorkflowRunner(prov, cfg).run(
        "/wish review src/math_ops.py", session_id="s-pol"
    )
    assert outcome.gate_passed is True
    assert "return a + b" in mod.read_text(encoding="utf-8")
    assert any(sid.endswith(":polish") for sid in prov.seen_sids)


class _DocProvider:
    def __init__(self) -> None:
        self.seen_sids: list[str] = []

    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        del attempt, cancel
        sid = request.session_id
        self.seen_sids.append(sid)
        if sid.endswith(":doc_plan"):
            return _resp(json.dumps({"axes": [
                {"id": 1, "name": "结构", "extreme_wish": "100问"},
                {"id": 2, "name": "表达", "extreme_wish": "1000问"},
                {"id": 3, "name": "排版", "extreme_wish": "1000问"},
            ]}))
        if ":ax" in sid:
            return _resp("P1 去掉裸链接，改用内嵌 [>>](url)")
        if sid.endswith(":doc_roi"):
            return _resp("Top 1: 修复裸链接并精简结构")
        if sid.endswith(":doc_exec"):
            return _resp("# 指南\n\n## 核心\n见 https://example.com/spec\n")
        if sid.endswith(":doc_lint_fix"):
            return _resp(
                "# 指南\n\n## 核心\n见规范 [>>](https://example.com/spec)\n"
            )
        return _resp("ok")


async def test_wish_doc_workflow_triggers_doc_lint_auto_fix() -> None:
    prov = _DocProvider()
    outcome = await WishWorkflowRunner(prov).run(
        "/wish 把这篇文档改写好一点\n\n# 草稿\n详见 https://example.com/spec",
        session_id="s-doc",
    )
    assert outcome.domain == "doc_polish"
    assert outcome.gate_passed is True
    assert "[>>](https://example.com/spec)" in outcome.final_text
    assert any(s.endswith(":doc_lint_fix") for s in prov.seen_sids)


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


class _FakeFeishu:
    async def send_text(self, channel_id: str, text: str) -> str:
        del channel_id, text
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
            return _resp(json.dumps({
                "north_star": "100x resilient queue",
                "axes": [
                    {"id": 1, "name": "容错", "extreme_wish": "100问"},
                    {"id": 2, "name": "性能", "extreme_wish": "1000问"},
                    {"id": 3, "name": "落地", "extreme_wish": "100问"},
                ],
            }))
        if ":ax" in sid:
            return _resp("- P1 分片队列 + 背压控制")
        if sid.endswith(":gen_synth"):
            return _resp("## 最终架构方案\n采用分片 WAL 队列与背压限流。")
        return _resp("normal-reply")


def _make_wish_scheduler(
    tmp_path: Path, provider: ModelProvider
) -> tuple[NikaScheduler, NikaLedger, OutputEventBus]:
    ledger = NikaLedger(tmp_path / "nika.db")
    bus = OutputEventBus(ledger)
    packs = {
        SpecialistId.MAIN: SpecialistPack(
            specialist=SpecialistId.MAIN,
            tools=frozenset(),
            skills=(),
            loop_config=LoopConfig(system_prompt="test main"),
        )
    }
    sched = NikaScheduler(SchedulerDeps(
        ledger=ledger,
        store=InMemoryEventStore(),
        provider=provider,
        runtime=NikaToolRuntime(),
        packs=packs,
        feishu_transport=_FakeFeishu(),  # type: ignore[arg-type]
        event_bus=bus,
    ))
    return sched, ledger, bus


async def test_scheduler_routes_wish_prompt_and_settles_with_live_steps(
    tmp_path: Path,
) -> None:
    sched, ledger, bus = _make_wish_scheduler(tmp_path, _GenWishProvider())
    emitted: list[OutputEvent] = []
    try:
        async with bus.subscribe("web:wish-1") as sub:
            tid = await sched.ingest(IngressEnvelope(
                event_id="evt_wish_1",
                thread_key="web:wish-1",
                source="web",
                actor_id="user_1",
                prompt="/wish 设计高并发异步任务队列架构",
                reply_target=ReplyTarget(kind=ReplyKind.WEB_ONLY),
                requested_specialist="main",
            ))
            await sched.drain()
            while not sub.empty():
                emitted.append(sub.get_nowait())
        settled = await ledger.get_task(tid)
        assert settled is not None and settled.status == TaskStatus.DONE
        assert {"step", "final"} <= {str(e.kind) for e in emitted}
        final_ev = next(e for e in emitted if str(e.kind) == "final")
        text = str(final_ev.payload.get("text", ""))
        assert "最终架构方案" in text and "`/wish` (`general`)" in text
    finally:
        await sched.close()
        await ledger.close()


# ---------------------------------------------------------------------------
# 5. V2 Perf & Stability Guarantees (GateCache, Smart Tests, Retry, Cancel)
# ---------------------------------------------------------------------------


async def test_verify_gate_cache_hit_and_invalidation(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    mod = tmp_path / "src" / "ok_mod.py"
    mod.write_text("def val() -> int:\n    return 1\n", encoding="utf-8")
    (tmp_path / "tests" / "test_ok_mod.py").write_text(
        "from ok_mod import val\n\n\n"
        "def test_v() -> None:\n    assert val() == 1\n",
        encoding="utf-8",
    )
    cache: GateCache = {}
    sc = WishToolScope(gate_cache=cache, test_fallback="skip")
    files = ["src/ok_mod.py"]
    r1 = await run_verify_gate_async(tmp_path, files=files, scope=sc)
    assert r1.passed and not r1.cached

    t0 = time.monotonic()
    r2 = await run_verify_gate_async(tmp_path, files=files, scope=sc)
    assert r2.passed and r2.cached
    assert (time.monotonic() - t0) < 0.05

    mod.write_text("def val() -> int:\n    return 2\n", encoding="utf-8")
    r3 = await run_verify_gate_async(tmp_path, files=files, scope=sc)
    assert not r3.passed and not r3.cached
    assert "PYTEST:" in r3.summary


async def test_verify_gate_smart_shard_targeting(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "alpha.py").write_text(
        "def hi() -> int:\n    return 1\n", encoding="utf-8"
    )
    (tmp_path / "src" / "solo.py").write_text(
        "def one() -> int:\n    return 1\n", encoding="utf-8"
    )
    (tmp_path / "tests" / "test_alpha.py").write_text(
        "from alpha import hi\n\n\n"
        "def test_hi() -> None:\n    assert hi() == 1\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_unrelated.py").write_text(
        "def test_boom() -> None:\n    assert False\n", encoding="utf-8"
    )
    sc_skip = WishToolScope(test_fallback="skip")
    r_match = await run_verify_gate_async(
        tmp_path, files=["src/alpha.py"], scope=sc_skip
    )
    assert r_match.passed

    r_solo_skip = await run_verify_gate_async(
        tmp_path, files=["src/solo.py"], scope=sc_skip
    )
    assert r_solo_skip.passed

    r_solo_all = await run_verify_gate_async(
        tmp_path,
        files=["src/solo.py"],
        scope=WishToolScope(test_fallback="all"),
    )
    assert not r_solo_all.passed and "PYTEST:" in r_solo_all.summary


async def test_wish_fanout_fault_isolation_and_shot_timeout_retry() -> None:
    class _FlakyProvider:
        def __init__(self) -> None:
            self.attempts = 0

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            self.attempts += 1
            if self.attempts == 1:
                await asyncio.sleep(0.25)
            return _resp("recovered")

    async def _noop(_line: str) -> None:
        return None

    prov = _FlakyProvider()
    cfg = WishWorkflowConfig(call_timeout_s=0.05)
    ctx = WishRunCtx(
        cfg, prov, prov, WishMeter(), "s-retry", asyncio.Event(), _noop, {}
    )
    text = await ctx.shot("t1", sp="sys", up="usr", stage="retry_test")
    assert text == "recovered" and prov.attempts == 2

    async def _fail() -> str:
        raise RuntimeError("shard_boom")

    async def _ok() -> str:
        return "ok_sibling"

    out = await ctx.fanout("iso_test", [_fail(), _ok()])
    assert out[0] == "[SHARD_ERROR] RuntimeError: shard_boom"
    assert out[1] == "ok_sibling"


async def test_worker_cancel_kills_running_subprocess_promptly(
    tmp_path: Path,
) -> None:
    class _SleepToolProvider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            return _resp(
                tool_calls=(
                    ToolCall("b1", "bash", '{"command":"sleep 30"}'),
                )
            )

    async def _noop(_line: str) -> None:
        return None

    cancel, prov = asyncio.Event(), _SleepToolProvider()
    ctx = WishRunCtx(
        WishWorkflowConfig(workspace_root=tmp_path),
        prov,
        prov,
        WishMeter(),
        "s-kill",
        cancel,
        _noop,
        {},
    )
    t0 = time.monotonic()

    async def _trigger() -> None:
        await asyncio.sleep(0.15)
        cancel.set()

    trig = asyncio.create_task(_trigger())
    with pytest.raises(asyncio.CancelledError):
        await ctx.worker(
            tmp_path,
            "ver1",
            sp="sys",
            prompt="run sleep",
            scope=ctx.scope("ver1"),
            max_steps=4,
        )
    await trig
    assert (time.monotonic() - t0) < 2.0


class _BlockingWishProvider:
    def __init__(self, started: asyncio.Event) -> None:
        self._started = started

    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        del request, attempt
        self._started.set()
        await cancel.wait()
        raise asyncio.CancelledError


async def test_scheduler_stop_cancels_active_wish_turn_promptly(
    tmp_path: Path,
) -> None:
    started = asyncio.Event()
    ledger = NikaLedger(tmp_path / "nika.db")
    packs = {
        SpecialistId.MAIN: SpecialistPack(
            specialist=SpecialistId.MAIN,
            tools=frozenset(),
            skills=(),
            loop_config=LoopConfig(system_prompt="test main"),
        )
    }
    sched = NikaScheduler(
        SchedulerDeps(
            ledger=ledger,
            store=InMemoryEventStore(),
            provider=_BlockingWishProvider(started),
            runtime=NikaToolRuntime(),
            packs=packs,
            feishu_transport=None,  # type: ignore[arg-type]
            event_bus=OutputEventBus(ledger),
        )
    )
    try:
        tid = await sched.ingest(
            IngressEnvelope(
                event_id="evt_wish_stop",
                thread_key="web:wish-stop",
                source="web",
                actor_id="u1",
                prompt="/wish 设计高可用分布式调度系统",
                reply_target=ReplyTarget(kind=ReplyKind.WEB_ONLY),
                requested_specialist="main",
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        t0 = time.monotonic()
        assert await sched.stop("web:wish-stop") is True
        await asyncio.wait_for(sched.drain(), timeout=2.0)
        assert (time.monotonic() - t0) < 2.0 and sched._wish_cancels == {}
        settled = await ledger.get_task(tid)
        assert settled is not None and settled.status == TaskStatus.FAILED
    finally:
        await sched.close()
        await ledger.close()


async def test_verify_gate_non_python_path_traversal_and_missing_files(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "app.js").write_text("export const x = 1;\n")
    (tmp_path / "tests" / "test_boom.py").write_text("assert False\n")

    rep_js = await run_verify_gate_async(tmp_path, files=["src/app.js"])
    assert rep_js.passed

    rep_esc = await run_verify_gate_async(
        tmp_path, files=["/etc/passwd", "../outside.py", "missing.py"]
    )
    assert not rep_esc.passed
    assert "no existing workspace files" in rep_esc.summary


async def test_sliding_gate_provider_timeout_retryable_fast_cancel() -> None:
    class _SlowProvider:
        def __init__(self) -> None:
            self.called = 0

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            self.called += 1
            await asyncio.sleep(0.3)
            return _resp("late")

    inner = _SlowProvider()
    wrapped = SlidingGateContextProvider(inner, WishMeter(), timeout_s=0.05)
    req = CandidateRequest("s1", 1, 1, (Message("user", "hi"),), ())
    with pytest.raises(ProviderError) as err:
        await wrapped.complete(req, attempt=1, cancel=asyncio.Event())
    assert err.value.retryable is True and inner.called == 1

    preset = asyncio.Event()
    preset.set()
    with pytest.raises(asyncio.CancelledError):
        await wrapped.complete(req, attempt=2, cancel=preset)
    assert inner.called == 1


async def test_wish_code_stage0_recon_runs_concurrently_with_stage1_planner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import nika.wish_gates as wg

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "mod.py").write_text("def f() -> int:\n    return 1\n")
    real_num, marks = wg.numbered_source, [0.0]

    def _slow_num(root: Path, rel: str, **kw: Any) -> str:
        time.sleep(0.2)
        return real_num(root, rel, **kw)

    monkeypatch.setattr(wg, "numbered_source", _slow_num)

    class _SlowPlanProvider(_ScriptedCodeProvider):
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            if request.session_id.endswith(":planner"):
                await asyncio.sleep(0.2)
                return _resp('{"shards":[{"file":"src/mod.py"}]}')
            if ":wk" in request.session_id and marks[0] == 0.0:
                marks[0] = time.monotonic()
            if ":coder" in request.session_id:
                return _resp("done")
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    t0 = time.monotonic()
    outcome = await WishWorkflowRunner(
        _SlowPlanProvider(), WishWorkflowConfig(workspace_root=tmp_path)
    ).run("/wish review src/mod.py", session_id="s-par")
    assert outcome.stage_metrics["0_recon"]["calls"] == 0
    assert outcome.stage_metrics["1_planner"]["calls"] == 1
    assert outcome.stage_metrics["0_recon"]["wall_s"] >= 0.18
    assert outcome.stage_metrics["1_planner"]["wall_s"] >= 0.18
    # Concurrent: 0.2s recon || 0.2s planner finishes in ~0.2s, NOT >= 0.4s!
    assert (marks[0] - t0) < 0.35


def test_wish_prompts_round3_edge_cases(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n")
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "ci.yml").write_text("name: ci\n")

    # Trailing Mermaid block MUST NOT be corrupted by strip_outer_md_fence.
    doc = "# T\n\n```mermaid\nflowchart LR\n  A --> B\n```"
    assert strip_outer_md_fence(doc) == doc
    assert strip_outer_md_fence(f"```markdown\n{doc}\n```") == doc

    # Planner JSON with trailing prose `{braces}` parses cleanly.
    txt = 'Plan: {"shards":[{"file":"a.py","extreme_lens":"L"}]} note {x}'
    sl = parse_json_slices(txt, key="shards", defaults=[("a.py", "D", "V")])
    assert sl[0][1] == "L"

    # split_roi_orders resists prefix collision & stops before ## ROI_STATS.
    roi = (
        "## FILE: src/a.py_x.py\nwrong\n"
        "## FILE: src/a.py\nright\n## ROI_STATS\n{}"
    )
    assert split_roi_orders(roi, ["src/a.py"], {})["src/a.py"] == "right"

    # Trailing space after /wish -> empty body; dotfiles kept; dedupe works.
    assert is_wish_prompt("/wish ")
    assert parse_wish_request("/wish ").body == ""
    assert clean_workspace_files(tmp_path, [".github/ci.yml"]) == [
        ".github/ci.yml"
    ]
    req = parse_wish_request(
        "/wish review src/a.py ./src/a.py src//a.py", workspace_root=tmp_path
    )
    assert req.target_files == ("src/a.py",)


async def test_wish_airlock_empty_set_and_no_bash_for_writers(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.py").write_text("x = 1\n")
    empty_reg = build_wish_tool_registry(
        tmp_path,
        WishToolScope(allow_write=True, allowed_write_paths=frozenset()),
    )
    denied = await empty_reg.execute(
        ToolCall("w0", "write", "{}"),
        {"path": "a.py", "content": "x = 2\n"},
        session_id="w0",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert denied.is_error  # type: ignore[union-attr]
    assert "airlock" in denied.content  # type: ignore[union-attr]

    async def _noop(_line: str) -> None:
        return None

    prov = _ScriptedCodeProvider()
    ctx = WishRunCtx(
        WishWorkflowConfig(workspace_root=tmp_path),
        prov, prov, WishMeter(), "s-air", asyncio.Event(), _noop, {},
    )
    a_path = frozenset({(tmp_path / "a.py").resolve()})
    coder_sc = ctx.scope("coder1", paths=a_path)
    assert coder_sc.allow_write is True and coder_sc.allow_bash is False
    ver_sc = ctx.scope("ver1")
    assert ver_sc.allow_write is False and ver_sc.allow_bash is True


async def test_verify_gate_empty_files_bits_scan_error_and_match_boundary(
    tmp_path: Path,
) -> None:
    from nika.wish_gates import _match_test

    rep_empty = await run_verify_gate_async(tmp_path, files=[])
    assert not rep_empty.passed

    (tmp_path / "bits.toml").write_text('min_version = "0.7.1"\n')
    (tmp_path / "broken.js").write_text("function {{{ invalid\n")
    rep_bad_js = await run_verify_gate_async(tmp_path, files=["broken.js"])
    assert not rep_bad_js.passed and "BITS:" in rep_bad_js.summary

    assert _match_test("ops", "test_loops") is False
    assert _match_test("app", "test_approval") is False
    assert _match_test("doc_lint", "test_wiki_feishu_doclint_hardening") is True
    assert _match_test("db", "test_db") is True


async def test_feishu_wish_newline_and_case_insensitive() -> None:
    class _DummySched:
        async def apply_control(self, action: Any) -> dict[str, Any]:
            del action
            return {"ok": True}

    nl_pass = await handle_feishu_slash_command(
        "/wish\n# 我的文章\n正文",
        thread_key="feishu:dm:2",
        actor_id="u1",
        scheduler=_DummySched(),
    )
    assert nl_pass is None
    up_usage = await handle_feishu_slash_command(
        "/WISH",
        thread_key="feishu:dm:2",
        actor_id="u1",
        scheduler=_DummySched(),
    )
    assert up_usage == WISH_USAGE_TEXT
    up_pass = await handle_feishu_slash_command(
        "/WISH 优化性能",
        thread_key="feishu:dm:2",
        actor_id="u1",
        scheduler=_DummySched(),
    )
    assert up_pass is None


def test_web_slash_router_wish_case_insensitive() -> None:
    script = (
        f"import {{ SlashCommandRouter }} from '{_STATIC}slash_commands.js';\n"
        "const r = new SlashCommandRouter({}, { notify: () => {}, "
        "slashCommands: () => [] });\n"
        "process.stdout.write(JSON.stringify("
        "[r.execute('/WISH'), r.execute('/WISH foo')]));\n"
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True, capture_output=True, text=True,
    )
    assert json.loads(proc.stdout) == ["handled", False]


async def test_doc_polish_kv_prefix_cache_shares_system_doc_prefix() -> None:
    seen_ax: list[tuple[str, str]] = []

    class _CaptureDocProvider(_DocProvider):
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            if ":ax" in request.session_id:
                seen_ax.append((
                    request.messages[0].content or "",
                    request.messages[1].content or "",
                ))
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    raw_doc = "# 长文原稿\n" + ("核心内容段。" * 40)
    await WishWorkflowRunner(_CaptureDocProvider()).run(
        f"/wish 润色这篇文档\n\n{raw_doc}", session_id="s-kv"
    )
    assert len(seen_ax) == 3
    assert len({sp for sp, _ in seen_ax}) == 1
    prefixes = [up.split("\n\n---\n分身#")[0] for _, up in seen_ax]
    assert len(set(prefixes)) == 1 and raw_doc in prefixes[0]


async def test_worker_turn_failed_isolated_as_shard_error(
    tmp_path: Path,
) -> None:
    class _ErrProvider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            raise ProviderError("HTTP 401 unauthorized", retryable=False)

    async def _noop(_line: str) -> None:
        return None

    prov = _ErrProvider()
    ctx = WishRunCtx(
        WishWorkflowConfig(workspace_root=tmp_path),
        prov, prov, WishMeter(), "s-fail", asyncio.Event(), _noop, {},
    )
    w_coro = ctx.worker(
        tmp_path, "ver1", sp="sys", prompt="check",
        scope=ctx.scope("ver1"), max_steps=2,
    )

    async def _ok() -> str:
        return "sibling_ok"

    outs = await ctx.fanout("ver_iso", [w_coro, _ok()])
    assert outs[0].startswith("[SHARD_ERROR] RuntimeError:")
    assert "401" in outs[0] and outs[1] == "sibling_ok"


async def test_wish_flaky_emit_and_empty_doc_and_all_shard_short_circuit(
    tmp_path: Path,
) -> None:
    async def _broken_emit(_line: str) -> None:
        raise ConnectionError("feishu 429")

    ok = await WishWorkflowRunner(_DocProvider()).run(
        "/wish 润色\n\n# 标题\n见 https://example.com/a",
        session_id="s-flaky", emit_progress=_broken_emit,
    )
    assert ok.gate_passed is True

    class _EmptyDocProv(_DocProvider):
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            if request.session_id.endswith((":doc_exec", ":doc_lint_fix")):
                return _resp("")
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    empty_out = await WishWorkflowRunner(_EmptyDocProv()).run(
        "/wish 润色\n\n# 原稿\n内容", session_id="s-empty"
    )
    assert empty_out.gate_passed is False and "# 原稿" in empty_out.final_text

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "x.py").write_text("x = 1\n")

    class _AllHuntFailProv(_ScriptedCodeProvider):
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            if ":wk" in request.session_id:
                raise ProviderError("down", retryable=False)
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    fail_p = _AllHuntFailProv()
    res = await WishWorkflowRunner(
        fail_p, WishWorkflowConfig(workspace_root=tmp_path)
    ).run("/wish review src/x.py", session_id="s-allfail")
    assert res.gate_passed is False and "全部分片失败" in res.final_text
    assert not any(":roi" in s for s in fail_p.seen_sids)


async def test_same_stem_tfile_nested_tests_stream_and_warm_http_reuse(
    tmp_path: Path,
) -> None:
    from nika.wish_gates import _resolve_tests, numbered_source
    from nika.wish_mode import _CodePipeline
    from nika.wish_prompts import WishRequest

    (tmp_path / "src" / "a").mkdir(parents=True)
    (tmp_path / "src" / "b").mkdir(parents=True)
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "src" / "auth.py").write_text("a\nb\nc\nd\n")
    (tmp_path / "tests" / "unit" / "test_auth.py").write_text(
        "def test_ok() -> None:\n    assert True\n"
    )
    assert numbered_source(tmp_path, "src/auth.py", start=2, max_lines=2) == (
        "L2: b\nL3: c"
    )
    assert _resolve_tests(tmp_path, ["src/auth.py"], (), "skip") == [
        "tests/unit/test_auth.py"
    ]

    async def _noop(_line: str) -> None:
        return None

    prov = _ScriptedCodeProvider()
    ctx = WishRunCtx(
        WishWorkflowConfig(workspace_root=tmp_path),
        prov, prov, WishMeter(), "s-st", asyncio.Event(), _noop, {},
    )
    req = WishRequest(
        "review", "code_audit", ("src/a/utils.py", "src/b/utils.py")
    )
    pipe = _CodePipeline(ctx, tmp_path, req)
    assert pipe._tfile("src/a/utils.py") != pipe._tfile("src/b/utils.py")

    import httpx

    async with httpx.AsyncClient() as ext:
        base = OpenAIProvider(
            model_id="m",
            base_url="http://127.0.0.1:9/v1",
            api_key="k",
            http_client=ext,
        )
        ov, owns = tier_provider(base, "off")
        assert isinstance(ov, OpenAIProvider) and ov.http_client is ext
        assert owns is False
        await close_tiered_provider(ov, owns_overlay=owns)
        assert not ext.is_closed


def test_round6_prompts_git_maxfiles_case_planner_and_roi(
    tmp_path: Path,
) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "hook.py").write_text("x = 1\n")
    for nm in ("a.md", "b.md", "c.toml", "d.yml", "README.MD", "App.PY"):
        (tmp_path / nm).write_text("x = 1\n")

    assert clean_workspace_files(tmp_path, [".git/hook.py"]) == []
    r_code = parse_wish_request(
        "/wish 参照 a.md b.md c.toml d.yml 优化 App.PY",
        workspace_root=tmp_path, max_files=4,
    )
    assert r_code.domain == "code_perf" and r_code.target_files == ("App.PY",)
    r_md = parse_wish_request("/wish 润色 README.MD", workspace_root=tmp_path)
    assert r_md.domain == "doc_polish" and r_md.target_files == ("README.MD",)

    plan = '{"shards":[{"file":"`./src/a.py`","extreme_lens":"LOCK"}]}'
    sl = parse_json_slices(
        plan, key="shards", defaults=[("src/a.py", "D", "V")]
    )
    assert sl[0][1] == "LOCK"

    roi = "### FILE：src/a.py:\nfix lock\n### DEFERRED\nlater"
    assert split_roi_orders(roi, ["src/a.py"], {})["src/a.py"] == "fix lock"


async def test_round6_gates_airlock_verify_atomic_write_clip_cancel(
    tmp_path: Path,
) -> None:
    from nika.wish_gates import _clip, _run_cmd

    f1 = (tmp_path / "a.py").resolve()
    f2 = (tmp_path / "b.py").resolve()
    f1.write_text("x = 1\n")
    f2.write_text("import os\ny = 2\n")
    reg = build_wish_tool_registry(
        tmp_path,
        WishToolScope(allow_write=True, allowed_write_paths=frozenset({f1})),
    )
    wr = await reg.execute(
        ToolCall("w1", "write", "{}"),
        {"path": "a.py", "content": "x = 42\n"},
        session_id="w1", turn=1, step=1, cancel=asyncio.Event(),
    )
    assert not wr.is_error  # type: ignore[union-attr]
    assert f1.read_text() == "x = 42\n"
    leftovers = await asyncio.to_thread(lambda: list(tmp_path.glob(".wish_*")))
    assert not leftovers

    # verify_gate MUST NOT run ruff --fix on b.py outside shard airlock!
    bad_g = await reg.execute(
        ToolCall("g1", "verify_gate", "{}"),
        {"files": ["b.py"]},
        session_id="w1", turn=1, step=2, cancel=asyncio.Event(),
    )
    assert bad_g.is_error  # type: ignore[union-attr]
    assert "airlock" in bad_g.content  # type: ignore[union-attr]
    assert "import os" in f2.read_text()

    clipped = _clip("FIRST_ERR" + ("x" * 2000) + "LAST_SUM")
    assert "FIRST_ERR" in clipped and "LAST_SUM" in clipped

    ev = asyncio.Event()
    ev.set()
    with pytest.raises(asyncio.CancelledError):
        await _run_cmd(tmp_path, ["true"], WishToolScope(cancel=ev))


async def test_round6_timeout_cancel_race_and_outer_task_cancel(
    tmp_path: Path,
) -> None:
    class _SlowSleepProv:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt
            cancel.set()
            await asyncio.sleep(0.3)
            return _resp("late")

    wrapped = SlidingGateContextProvider(
        _SlowSleepProv(), WishMeter(), timeout_s=0.05
    )
    req = CandidateRequest("s1", 1, 1, (Message("user", "hi"),), ())
    with pytest.raises(asyncio.CancelledError):
        await wrapped.complete(req, attempt=1, cancel=asyncio.Event())

    class _SleepToolProv:
        async def complete(
            self, request: CandidateRequest, *,
            attempt: int, cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            return _resp(tool_calls=(
                ToolCall("b1", "bash", '{"command":"sleep 30"}'),
            ))

    async def _noop(_line: str) -> None:
        return None

    prov = _SleepToolProv()
    ctx = WishRunCtx(
        WishWorkflowConfig(workspace_root=tmp_path),
        prov, prov, WishMeter(), "s-outer", asyncio.Event(), _noop, {},
    )
    t0 = time.monotonic()
    task = asyncio.create_task(ctx.worker(
        tmp_path, "ver1", sp="sys", prompt="sleep",
        scope=ctx.scope("ver1"), max_steps=2,
    ))
    await asyncio.sleep(0.15)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (time.monotonic() - t0) < 2.0


async def test_round6_taskgroup_unwrap_and_stage3_short_circuit(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "m.py").write_text("x = 1\n")

    class _PlanBoom(_ScriptedCodeProvider):
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            if request.session_id.endswith(":planner"):
                raise ProviderError("HTTP 503", retryable=False)
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    with pytest.raises(ProviderError, match="HTTP 503"):
        await WishWorkflowRunner(
            _PlanBoom(), WishWorkflowConfig(workspace_root=tmp_path)
        ).run("/wish review src/m.py", session_id="s-eg")

    class _VerBoom(_ScriptedCodeProvider):
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            if ":ver" in request.session_id:
                raise ProviderError("ver down", retryable=False)
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    vp = _VerBoom()
    out = await WishWorkflowRunner(
        vp, WishWorkflowConfig(workspace_root=tmp_path)
    ).run("/wish review src/m.py", session_id="s-vb")
    assert out.gate_passed is False
    assert not any(":roi" in s for s in vp.seen_sids)


async def test_round6_general_empty_synth_and_scheduler_ws_and_palette(
    tmp_path: Path,
) -> None:
    class _EmptyGen(_GenWishProvider):
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            if request.session_id.endswith(":gen_synth"):
                return _resp("")
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    res = await WishWorkflowRunner(_EmptyGen()).run(
        "/wish 设计异步调度系统", session_id="s-eg2"
    )
    assert res.gate_passed is False and "分片队列" in res.final_text

    allowed = tmp_path / "allowed"
    sub = allowed / "repo"
    outside = tmp_path / "outside"
    sub.mkdir(parents=True)
    outside.mkdir()
    sched, ledger, _ = _make_wish_scheduler(tmp_path, _GenWishProvider())
    try:
        sched._deps = SchedulerDeps(
            ledger=ledger,
            store=InMemoryEventStore(),
            provider=_GenWishProvider(),
            runtime=NikaToolRuntime(),
            packs=sched._deps.packs,
            feishu_transport=_FakeFeishu(),  # type: ignore[arg-type]
            outbound_roots=(allowed,),
        )
        assert sched._resolve_wish_workspace("repo") == sub.resolve()
        assert sched._resolve_wish_workspace(str(outside)) is None
        assert sched._resolve_wish_workspace("../outside") is None
    finally:
        await sched.close()
        await ledger.close()


def test_round6_web_root_palette_contains_wish() -> None:
    script = (
        f"import {{ buildRootCommands }} from '{_STATIC}palette_items.js';\n"
        "const items = buildRootCommands(() => ({}), { startWish: () => {} });\n"
        "process.stdout.write(JSON.stringify("
        "items.some((i) => i.hint === '/wish')));\n"
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True, capture_output=True, text=True,
    )
    assert json.loads(proc.stdout) is True


# ---------------------------------------------------------------------------
# 6. Round 3 Review Blocker Regressions
# ---------------------------------------------------------------------------


async def test_stage5_all_coders_failed_returns_failure_not_pass(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    mod = tmp_path / "src" / "math_ops.py"
    original = "def add(a: int, b: int) -> int:\n    return a - b\n"
    mod.write_text(original, encoding="utf-8")

    class _DeadCoderProvider(_ScriptedCodeProvider):
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            if ":coder" in request.session_id:
                raise RuntimeError("coder worker crashed before editing")
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    outcome = await WishWorkflowRunner(
        _DeadCoderProvider(), WishWorkflowConfig(workspace_root=tmp_path)
    ).run("/wish review src/math_ops.py", session_id="s-dead-coder")
    assert outcome.gate_passed is False
    assert "全部落地分片失败" in outcome.final_text
    assert "PASS" not in outcome.final_text
    assert mod.read_text(encoding="utf-8") == original


async def test_stage5_partial_coder_failure_marks_partial(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "math_ops.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "other.py").write_text(
        "def ping() -> int:\n    return 1\n", encoding="utf-8"
    )

    class _HalfDeadCoderProvider(_ScriptedCodeProvider):
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            sid = request.session_id
            if sid.endswith(":planner"):
                return _resp("{}")
            if sid.endswith(":roi"):
                return _resp(
                    "## FILE: src/math_ops.py\n- fix add return a + b\n"
                    "## FILE: src/other.py\n- add docstring\n"
                )
            if sid.endswith(":coder2"):
                raise TimeoutError("coder2 timed out")
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    outcome = await WishWorkflowRunner(
        _HalfDeadCoderProvider(), WishWorkflowConfig(workspace_root=tmp_path)
    ).run(
        "/wish review src/math_ops.py src/other.py", session_id="s-half-coder"
    )
    assert outcome.gate_passed is False
    assert "PARTIAL" in outcome.final_text
    assert "落地分片失败" in outcome.final_text
    assert "return a + b" in (
        tmp_path / "src" / "math_ops.py"
    ).read_text(encoding="utf-8")


async def test_roi_orders_skip_shard_errors_and_unapproved_files(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("a = 1\n", encoding="utf-8")
    (tmp_path / "src" / "b.py").write_text("b = 2\n", encoding="utf-8")
    roi = "## DEFERRED_BACKLOG\n- none\n## ROI_STATS\n0 approved"
    verifiers = {
        "src/a.py": "## CONFIRMED DEFECTS\nnone\n## REJECTED SUMMARY\nclean",
        "src/b.py": "[SHARD_ERROR] TimeoutError: worker timed out",
    }
    assert split_roi_orders(roi, ["src/a.py", "src/b.py"], verifiers) == {}

    seen_coders: list[str] = []

    class _NoOrderProvider(_ScriptedCodeProvider):
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            sid = request.session_id
            if sid.endswith(":planner"):
                return _resp("{}")
            if sid.endswith(":ver2"):
                raise RuntimeError("verifier 2 crashed")
            if sid.endswith(":roi"):
                return _resp(roi)
            if ":coder" in sid:
                seen_coders.append(sid)
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    out = await WishWorkflowRunner(
        _NoOrderProvider(), WishWorkflowConfig(workspace_root=tmp_path)
    ).run("/wish review src/a.py src/b.py", session_id="s-no-orders")
    assert seen_coders == []
    assert out.gate_passed is False
    assert "PARTIAL" in out.final_text
    assert "验真分片失败" in out.final_text
    assert "PASS（全门禁全绿）" not in out.final_text


async def test_bits_missing_fail_closed_and_bits_bin_env_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "bits.toml").write_text('min_version = "0.7.1"\n')
    (tmp_path / "app.js").write_text("export const x = 1;\n")
    monkeypatch.delenv("BITS_BIN", raising=False)
    monkeypatch.setattr("nika.wish_gates._bin", lambda rr, name: None)
    missing = await run_verify_gate_async(tmp_path, files=["app.js"])
    assert not missing.passed and "BITS:" in missing.summary

    fake_bits = tmp_path / "fake_bits"
    fake_bits.write_text(
        "#!/bin/sh\necho 'Violations: 0'\necho 'Scan errors: 0'\nexit 0\n"
    )
    fake_bits.chmod(0o755)
    monkeypatch.undo()
    monkeypatch.setattr(
        "nika.wish_gates._base_env", lambda rr: (("PATH", "/usr/bin:/bin"),)
    )
    cargo_bits = tmp_path / "home" / ".cargo" / "bin" / "bits"
    cargo_bits.parent.mkdir(parents=True)
    cargo_bits.write_text(fake_bits.read_text(encoding="utf-8"))
    cargo_bits.chmod(0o755)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.setattr("shutil.which", lambda name: None)
    from nika.wish_gates import _bin

    assert _bin(tmp_path, "bits") == str(cargo_bits)
    found = await run_verify_gate_async(
        tmp_path, files=["app.js"], scope=WishToolScope(test_fallback="skip")
    )
    assert found.passed, found.summary

    monkeypatch.setenv("BITS_BIN", str(fake_bits))
    assert _bin(tmp_path, "bits") == str(fake_bits)


async def test_bits_scan_errors_and_nonzero_exit_fail_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nika.wish_gates import _check

    fake_bits = tmp_path / "fake_bits"
    fake_bits.write_text(
        "#!/bin/sh\necho 'Violations: 0'\necho 'Scan errors: 2'\nexit 0\n"
    )
    fake_bits.chmod(0o755)
    monkeypatch.setattr(
        "nika.wish_gates._base_env", lambda rr: (("PATH", "/usr/bin:/bin"),)
    )
    scan_err = await _check(
        tmp_path, "BITS", [str(fake_bits)], WishToolScope()
    )
    assert scan_err is not None and "Scan errors: 2" in scan_err

    fake_bits.write_text(
        "#!/bin/sh\necho 'Violations: 0'\necho 'Scan errors: 0'\nexit 1\n"
    )
    rc_err = await _check(
        tmp_path, "BITS", [str(fake_bits)], WishToolScope()
    )
    assert rc_err is not None and rc_err.startswith("BITS:")


async def test_verify_gate_test_files_enforce_airlock_and_readonly(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    outside = tmp_path / "b.py"
    outside.write_text("import os\ny = 2\n", encoding="utf-8")
    reg = build_wish_tool_registry(
        tmp_path,
        WishToolScope(
            allow_write=True,
            allowed_write_paths=frozenset({(tmp_path / "a.py").resolve()}),
            test_fallback="skip",
        ),
    )
    res = await reg.execute(
        ToolCall("g1", "verify_gate", "{}"),
        {"files": ["a.py"], "test_files": ["b.py"]},
        session_id="s:coder1",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert res.is_error  # type: ignore[union-attr]
    assert "airlock" in res.content  # type: ignore[union-attr]
    assert "import os" in outside.read_text(encoding="utf-8")


async def test_worker_gate_caches_isolated_and_uncached_bypass(
    tmp_path: Path,
) -> None:
    from nika.wish_gates import _gate_digest

    (tmp_path / "tests").mkdir()
    (tmp_path / "a.py").write_text(
        "from b import val\n\n\ndef get() -> int:\n    return val\n"
    )
    (tmp_path / "b.py").write_text("val = 1\n")
    (tmp_path / "tests" / "test_a.py").write_text(
        "from a import get\n\n\ndef test_get() -> None:\n"
        "    assert get() == 1\n"
    )

    async def _noop(_line: str) -> None:
        return None

    prov = _ScriptedCodeProvider()
    ctx = WishRunCtx(
        WishWorkflowConfig(workspace_root=tmp_path),
        prov,
        prov,
        WishMeter(),
        "s-cache",
        asyncio.Event(),
        _noop,
    )
    sc1 = ctx.scope("coder1", paths=frozenset({(tmp_path / "a.py").resolve()}))
    sc2 = ctx.scope("coder2", paths=frozenset({(tmp_path / "b.py").resolve()}))
    assert sc1.gate_cache is not None and sc2.gate_cache is not None
    assert sc1.gate_cache is not sc2.gate_cache
    assert ctx.scope("stage6").gate_cache is None

    sc = WishToolScope(gate_cache={}, test_fallback="skip")
    first = await run_verify_gate_async(
        tmp_path, files=["a.py"], test_files=["tests/test_a.py"], scope=sc
    )
    assert first.passed
    key = _gate_digest(tmp_path, ["a.py"], ["tests/test_a.py"])
    assert key in sc.gate_cache  # type: ignore[operator]

    (tmp_path / "b.py").write_text("val = 999\n")
    uncached = await run_verify_gate_async(
        tmp_path,
        files=["a.py"],
        test_files=["tests/test_a.py"],
        scope=sc,
        use_cache=False,
    )
    assert not uncached.passed and not uncached.cached
    assert "PYTEST:" in uncached.summary


async def test_stream_cancel_finish_reason_aborts_shot_without_partial(
    tmp_path: Path,
) -> None:
    import httpx

    class _CancelledProvider:
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del request, attempt, cancel
            return ModelResponse(
                content="partial", finish_reason=FinishReason.CANCELLED
            )

    prov = SlidingGateContextProvider(_CancelledProvider(), WishMeter())
    req = CandidateRequest("s:c", 1, 1, (Message("user", "hi"),), ())
    with pytest.raises(asyncio.CancelledError):
        await prov.complete(req, attempt=1, cancel=asyncio.Event())

    cancel_ev = asyncio.Event()
    streams: list[Any] = []

    def _sse(_request: httpx.Request) -> httpx.Response:
        async def _gen() -> Any:
            head = {
                "choices": [
                    {"delta": {"content": "## 半截回答"}, "finish_reason": None}
                ]
            }
            yield f"data: {json.dumps(head)}\n\n".encode()
            await asyncio.sleep(0.02)
            cancel_ev.set()
            tail = {
                "choices": [
                    {"delta": {"content": "不应交付"}, "finish_reason": "stop"}
                ]
            }
            yield f"data: {json.dumps(tail)}\n\n".encode()
            yield b"data: [DONE]\n\n"

        gen = _gen()
        streams.append(gen)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=gen,
        )

    transport = httpx.MockTransport(_sse)
    async with httpx.AsyncClient(transport=transport) as client:
        oai = OpenAIProvider(
            model_id="m",
            base_url="http://127.0.0.1:9/v1",
            api_key="dummy",
            http_client=client,
        )

        class _HybridProvider(_GenWishProvider):
            async def complete(
                self,
                request: CandidateRequest,
                *,
                attempt: int,
                cancel: asyncio.Event,
            ) -> ModelResponse:
                if request.session_id.endswith(":gen_synth"):
                    return await oai.complete(
                        request, attempt=attempt, cancel=cancel
                    )
                return await super().complete(
                    request, attempt=attempt, cancel=cancel
                )

        try:
            with pytest.raises(asyncio.CancelledError):
                await WishWorkflowRunner(_HybridProvider()).run(
                    "/wish 设计一套高并发异步任务调度架构",
                    session_id="s-stream-cancel",
                    cancel=cancel_ev,
                )
        finally:
            for gen in streams:
                await gen.aclose()
            await asyncio.sleep(0)


async def test_scheduler_wish_never_delivers_after_cancel_event(
    tmp_path: Path,
) -> None:
    emitted: list[OutputEvent] = []
    sched_box: dict[str, NikaScheduler] = {}
    ledger_box: dict[str, NikaLedger] = {}

    class _CancelOnSynthProvider(_GenWishProvider):
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            if request.session_id.endswith(":gen_synth"):
                await ledger_box["l"].cancel_open_card_tasks("web:w-cancel")
                for ev in sched_box["s"]._wish_cancels.values():
                    ev.set()
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    sched, ledger, bus = _make_wish_scheduler(
        tmp_path, _CancelOnSynthProvider()
    )
    sched_box["s"] = sched
    ledger_box["l"] = ledger
    try:
        async with bus.subscribe("web:w-cancel") as sub:
            tid = await sched.ingest(IngressEnvelope(
                event_id="evt_w_cancel",
                thread_key="web:w-cancel",
                source="web",
                actor_id="u1",
                prompt="/wish 设计高可用分布式调度系统",
                reply_target=ReplyTarget(kind=ReplyKind.WEB_ONLY),
                requested_specialist="main",
            ))
            await sched.drain()
            while not sub.empty():
                emitted.append(sub.get_nowait())
        settled = await ledger.get_task(tid)
        assert settled is not None and settled.status == TaskStatus.FAILED
        assert "final" not in {str(e.kind) for e in emitted}
        assert not (settled.summary or "").strip()
    finally:
        await sched.close()
        await ledger.close()


async def test_overlay_backend_params_ignores_private_owned_client() -> None:
    from nika.models import overlay_backend_params

    base = OpenAIProvider(
        model_id="m", base_url="http://127.0.0.1:9/v1", api_key="k"
    )
    ov = overlay_backend_params(base, {"temperature": 0.6})
    assert isinstance(ov, OpenAIProvider)
    assert ov.http_client is None
    assert ov.default_parameters["temperature"] == 0.6
    await base.close()
    ov_client = await ov._clients.client()
    assert not ov_client.is_closed
    await ov.close()


def test_atomic_write_and_edits_preserve_mode_and_survive_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import stat

    from nika.workspace import _apply_edit

    script = tmp_path / "run.sh"
    script.write_text("#!/bin/sh\necho old\n", encoding="utf-8")
    script.chmod(0o755)

    write_text_atomic(script, "#!/bin/sh\necho new\n")
    assert stat.S_IMODE(script.stat().st_mode) == 0o755
    apply_batch_edit(
        script, [{"old_text": "echo new", "new_text": "echo batch"}]
    )
    assert stat.S_IMODE(script.stat().st_mode) == 0o755
    _apply_edit(script, "echo batch", "echo edit")
    assert stat.S_IMODE(script.stat().st_mode) == 0o755
    before = script.read_text(encoding="utf-8")
    assert before == "#!/bin/sh\necho edit\n"

    def _boom(_src: str, _dst: str) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", _boom)
    with pytest.raises(OSError):
        apply_batch_edit(script, [{"old_text": "echo edit", "new_text": "x"}])
    assert script.read_text(encoding="utf-8") == before
    assert list(tmp_path.glob(".wish_*")) == []


def test_web_palette_start_wish_closes_palette() -> None:
    script = (
        f"import {{ createPaletteActions }} from '{_STATIC}wiring.js';\n"
        "const calls = [];\n"
        "const app = {\n"
        "  curTheme: 'dark',\n"
        "  model: { sourceFilter: '', showArchived: false },\n"
        "  palette: { close: () => calls.push('close'),"
        " open: () => calls.push('open') },\n"
        "  composer: { specialist: 'main', workspace: '',"
        " setInputValue: (v) => calls.push('input:' + v),"
        " focus: () => calls.push('focus') },\n"
        "};\n"
        "app.paletteActions = createPaletteActions(app);\n"
        "app.paletteActions.commands().find((c) => c.hint === '/wish').run();\n"
        "process.stdout.write(JSON.stringify(calls));\n"
    )
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        check=True, capture_output=True, text=True,
    )
    assert json.loads(proc.stdout) == ["close", "input:/wish ", "focus"]


async def test_tfile_dotted_stem_is_collectable_by_pytest(
    tmp_path: Path,
) -> None:
    from nika.wish_mode import _CodePipeline

    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "foo.bar.py").write_text(
        "def val() -> int:\n    return 1\n", encoding="utf-8"
    )
    req = parse_wish_request(
        "/wish review src/foo.bar.py", workspace_root=tmp_path
    )
    prov = _ScriptedCodeProvider()
    ctx = WishRunCtx(
        WishWorkflowConfig(workspace_root=tmp_path),
        prov,
        prov,
        WishMeter(),
        "s-dot",
        asyncio.Event(),
        _noop_async,
    )
    t_rel = _CodePipeline(ctx, tmp_path, req)._tfile("src/foo.bar.py")
    assert t_rel == "tests/test_wish_fixes_foo_bar.py"
    (tmp_path / t_rel).write_text(
        "def test_val() -> None:\n    assert True\n", encoding="utf-8"
    )
    rep = await run_verify_gate_async(
        tmp_path,
        files=["src/foo.bar.py"],
        test_files=[t_rel],
        scope=WishToolScope(test_fallback="skip"),
    )
    assert rep.passed, rep.summary


async def _noop_async(_line: str) -> None:
    return None


async def test_hunter_partial_failure_marks_partial_and_filters_errors(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "math_ops.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "b.py").write_text(
        "def sub(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
    )
    roi_inputs: list[str] = []
    seen_sids: list[str] = []

    class _HunterFailProvider(_ScriptedCodeProvider):
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            sid = request.session_id
            seen_sids.append(sid)
            if sid.endswith(":planner"):
                return _resp("{}")
            if sid.endswith(":wk2"):
                raise ProviderError("HTTP 502 hunter down", retryable=False)
            if sid.endswith(":roi"):
                roi_inputs.append(request.messages[-1].content or "")
                return _resp("## FILE: src/math_ops.py\n- fix return a + b\n")
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    out = await WishWorkflowRunner(
        _HunterFailProvider(), WishWorkflowConfig(workspace_root=tmp_path)
    ).run(
        "/wish review src/math_ops.py src/b.py", session_id="s-hunt-part"
    )
    assert out.gate_passed is False
    assert "PARTIAL" in out.final_text
    assert "扫雷分片失败" in out.final_text
    assert "PASS（全门禁全绿）" not in out.final_text
    assert not any(s.endswith(":ver2") for s in seen_sids)
    assert roi_inputs and "[SHARD_ERROR]" not in roi_inputs[0]
    assert "return a + b" in (
        tmp_path / "src" / "math_ops.py"
    ).read_text(encoding="utf-8")


async def test_polish_skipped_without_approved_orders_and_crash_degrades(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    mod = tmp_path / "src" / "a.py"
    mod.write_text("import os\n\n\ndef f() -> int:\n    return 1\n")
    seen_sids: list[str] = []

    class _ZeroRoiProvider(_ScriptedCodeProvider):
        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            sid = request.session_id
            seen_sids.append(sid)
            if sid.endswith(":roi"):
                return _resp("## DEFERRED_BACKLOG\n- all deferred\n")
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    out_zero = await WishWorkflowRunner(
        _ZeroRoiProvider(), WishWorkflowConfig(workspace_root=tmp_path)
    ).run("/wish 优化性能 src/a.py", session_id="s-zero-roi")
    assert out_zero.gate_passed is False
    assert "PARTIAL" in out_zero.final_text
    assert not any(s.endswith(":polish") for s in seen_sids)
    assert "import os" in mod.read_text(encoding="utf-8")

    (tmp_path / "src" / "math_ops.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
    )
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_math_ops.py").write_text(
        "from math_ops import add\n\n\ndef test_add() -> None:\n"
        "    assert add(2, 3) == 5\n"
    )

    class _CrashingPolishProvider(_ScriptedCodeProvider):
        def __init__(self) -> None:
            super().__init__(polish_mode=True)
            self.polish_scope_paths: frozenset[Path] | None = None

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            if request.session_id.endswith(":polish"):
                raise ProviderError("HTTP 503 overloaded", retryable=False)
            if request.session_id.endswith(":roi"):
                return _resp("## FILE: src/math_ops.py\n- fix add\n")
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    out_crash = await WishWorkflowRunner(
        _CrashingPolishProvider(), WishWorkflowConfig(workspace_root=tmp_path)
    ).run(
        "/wish review src/math_ops.py src/a.py", session_id="s-pol-crash"
    )
    assert out_crash.gate_passed is False
    assert "PARTIAL" in out_crash.final_text
    assert "POLISH:" in out_crash.final_text
    assert "PYTEST:" in out_crash.final_text


async def test_polish_airlock_limited_to_approved_files(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "math_ops.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
    )
    unapproved = tmp_path / "src" / "unapproved.py"
    unapproved.write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_math_ops.py").write_text(
        "from math_ops import add\n\n\ndef test_add() -> None:\n"
        "    assert add(2, 3) == 5\n"
    )

    class _ProbingPolishProvider(_ScriptedCodeProvider):
        def __init__(self) -> None:
            super().__init__(polish_mode=True)
            self.probed = False

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            sid = request.session_id
            if sid.endswith(":roi"):
                return _resp("## FILE: src/math_ops.py\n- fix add\n")
            if sid.endswith(":polish") and not self.probed:
                self.probed = True
                bad = json.dumps({
                    "path": "src/unapproved.py",
                    "edits": [{"old_text": "x = 1", "new_text": "x = 2"}],
                })
                return _resp(tool_calls=(ToolCall("p0", "batch_edit", bad),))
            return await super().complete(
                request, attempt=attempt, cancel=cancel
            )

    out = await WishWorkflowRunner(
        _ProbingPolishProvider(), WishWorkflowConfig(workspace_root=tmp_path)
    ).run(
        "/wish review src/math_ops.py src/unapproved.py",
        session_id="s-pol-airlock",
    )
    assert out.gate_passed is True
    assert unapproved.read_text(encoding="utf-8") == "x = 1\n"


async def test_pytest_no_tests_collected_and_multi_bits_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    rep = await run_verify_gate_async(
        tmp_path,
        files=["a.py"],
        test_files=["tests"],
        scope=WishToolScope(test_fallback="skip"),
    )
    assert rep.passed, rep.summary

    from nika.wish_gates import _positive_metric

    out = "Violations: 0\nScan errors: 0\nScan errors: 3\n"
    assert _positive_metric(out, "Scan errors") is True
    assert _positive_metric("Scan errors: 0", "Scan errors") is False


def test_write_text_atomic_new_file_respects_umask(tmp_path: Path) -> None:
    import os
    import stat

    old = os.umask(0o022)
    try:
        target = tmp_path / "new_script.py"
        write_text_atomic(target, "x = 1\n")
        assert stat.S_IMODE(target.stat().st_mode) == 0o644
    finally:
        os.umask(old)
