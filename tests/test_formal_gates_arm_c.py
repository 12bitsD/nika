"""Arm C contract tests: spec_card, prove_audit, hard gates, and bench_adapter."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from nextloop import Completed, ToolCall, ToolRegistry

from nika.contracts import ALL_DECLARED_TOOLS
from nika.formal.bench_adapter import register_bench_tools
from nika.formal.explorer import run_state_check
from nika.formal.gates import ProveGateKeeper, run_prove_audit
from nika.formal.spec_card import audit_spec_card, run_spec_card
from tests.support import REPO_ROOT

BENCH_ROOT = Path("/Users/user/.nika/scratch/2026-12-17-formal-bench")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _spec_payload(tier: str = "high") -> dict[str, Any]:
    return {
        "action": "init",
        "task_id": "task_arm_c",
        "tier": tier,
        "scope": {
            "entrypoints": ["src/nika/storage/watch_fsm.py"],
            "unmodeled": ["cancel", "run_now"],
            "assumptions": ["single writer per watch"],
            "state_machine": "src/nika/storage/watch_fsm.py:step_watch",
        },
        "information_layers": [
            {"layer": "events", "keys": ["turn", "step", "call_id"]},
            {"layer": "message", "lost": ["turn", "step"]},
        ],
        "invariants": [
            {
                "id": "INV-1_terminal",
                "kind": "safety",
                "expr": "terminal state has no running lease",
                "check_ref": "tests/test_formal_watch.py",
            }
        ],
        "optimality_contract": {
            "level": "det",
            "metrics": ["loc", "e2e_ms"],
            "budget": "e2e_ms <= 1000ms",
            "stop_rounds": 2,
        },
    }


# 1. spec_card init + static audit rejects prose-only invariants & unsound det claims
def test_spec_card_init_and_audit_flags_prose_and_unsound_det(
    tmp_path: Path,
) -> None:
    bad = _spec_payload()
    bad["invariants"] = [
        {"id": "INV-prose", "kind": "safety", "expr": "works correctly", "check_ref": ""}
    ]
    res = run_spec_card(bad, root=tmp_path)
    assert (tmp_path / ".nika" / "specs" / "task_arm_c.json").is_file()
    assert res["metrics_locked"] is True

    audited = audit_spec_card("task_arm_c", root=tmp_path)
    codes = {f["code"] for f in audited["findings"]}
    assert "UNVERIFIED_PROSE" in codes
    assert audited["ok"] is False

    unsound = _spec_payload()
    unsound["scope"]["state_machine"] = ""
    unsound["information_layers"] = []
    run_spec_card(unsound, root=tmp_path)
    audited2 = audit_spec_card("task_arm_c", root=tmp_path)
    assert "UNSOUND_CLAIM" in {f["code"] for f in audited2["findings"]}


# 2. state_check + prove_audit all green -> one-page [PROVED-DET] summary
def test_prove_audit_green_with_state_check_receipt(tmp_path: Path) -> None:
    run_spec_card(_spec_payload(), root=tmp_path)
    formal_test = tmp_path / "tests" / "test_formal_watch.py"
    formal_test.parent.mkdir(parents=True, exist_ok=True)
    formal_test.write_text(
        "def test_terminal():\n    assert True\n", encoding="utf-8"
    )
    sc = run_state_check(
        {
            "task_id": "task_arm_c",
            "lang": "python",
            "module": "src/nika/storage/watch_fsm.py",
            "step_fn": "step_watch",
            "state_of": lambda tr: tr.snap,
            "initials": [{"state": "sleeping", "schedule_kind": "once"}],
            "initial_factory": "tests.test_formal_explorer:_watch_initials",
            "events": ["claim_wake", "settle_done", "timer_tick"],
            "key_of": "tests.test_formal_explorer:_watch_key",
            "invariants": {"INV-1_terminal": "tests.test_formal_explorer:_watch_terminal_inv"},
            "mutants": [
                {
                    "name": "lease_leak",
                    "when": {"state": "done"},
                    "set_fields": {"lease": "running"},
                }
            ],
        },
        cwd=REPO_ROOT,
        read_roots=(REPO_ROOT,),
        out_dir=tmp_path / ".nika",
    )
    assert sc.ok is True
    keeper = ProveGateKeeper(tmp_path)
    keeper.record_measurements("task_arm_c", {"loc": 40, "e2e_ms": 100})
    audited = run_prove_audit(
        {"task_id": "task_arm_c", "base_ref": ""}, root=tmp_path
    )
    assert audited["ok"] is True, audited
    assert audited["gates"]["G1_proof_valid"] is True
    assert "[PROVED-DET]" in audited["summary_md"]
    assert "[EVAL-EMPIRICAL]" in audited["summary_md"]


# 3. SPEC_CONTRACT_CHANGED blocks silent edits to formal assertions / FSM guards
def test_spec_contract_changed_blocks_unexplained_assertion_edits(
    tmp_path: Path,
) -> None:
    run_spec_card(_spec_payload(), root=tmp_path)
    keeper = ProveGateKeeper(tmp_path)
    test_file = tmp_path / "tests" / "test_formal_watch.py"
    test_file.parent.mkdir(parents=True, exist_ok=True)
    original = "def test_terminal():\n    assert terminal_ok(s)\n"
    test_file.write_text(original, encoding="utf-8")
    keeper.track_edit("task_arm_c", test_file, content=original, action="write")

    loosened = "def test_terminal():\n    assert True\n"
    blocked = keeper.check_spec_contract(
        "task_arm_c", test_file, content=loosened, before=original
    )
    assert blocked.startswith("SPEC_CONTRACT_CHANGED")

    explained = keeper.check_spec_contract(
        "task_arm_c",
        test_file,
        content=loosened,
        before=original,
        reason="拆分终态断言到辅助谓词，保护范围不变，未放宽",
    )
    assert explained == ""
    events = keeper.contract_events("task_arm_c")
    assert events and events[-1]["code"] == "SPEC_CONTRACT_CHANGED"
    assert events[-1]["needs_blind_review"] is True

    fsm_file = tmp_path / "watch_fsm.py"
    fsm_before = 'def step(s, ev):\n    if s["state"] in TERMINAL:\n        return s\n'
    fsm_after = "def step(s, ev):\n    return s\n"
    guard_block = keeper.check_spec_contract(
        "task_arm_c", fsm_file, content=fsm_after, before=fsm_before
    )
    assert guard_block.startswith("SPEC_CONTRACT_CHANGED")


# 4. PATCH_ACCRETION_HALT fires when file edited >=6 times and grows >2x
def test_patch_accretion_halt_blocks_runaway_patching(tmp_path: Path) -> None:
    keeper = ProveGateKeeper(tmp_path)
    target = tmp_path / "models.py"
    v0 = "\n".join(["def f(x):"] + [f"    y_{i} = {i}" for i in range(24)]) + "\n"
    target.write_text(v0, encoding="utf-8")
    assert (
        keeper.track_edit("task_acc", target, content=v0, before=v0, action="write")
        == ""
    )

    blocked_at = -1
    prev = v0
    for round_idx in range(1, 7):
        grown = "\n".join(
            ["def f(x):"]
            + [f"    y_{i} = {i}" for i in range(24 + round_idx * 8)]
        ) + "\n"
        msg = keeper.track_edit(
            "task_acc", target, content=grown, before=prev, action="edit"
        )
        prev = grown
        if msg:
            blocked_at = round_idx
            assert "PATCH_ACCRETION_HALT" in msg
            break
    assert blocked_at == 6


# 5. Prompts / skills are byte-identical to Arm A and the frozen benchmark
def test_arm_c_prompts_and_skills_match_benchmark_byte_for_byte() -> None:
    assert "spec_card" in ALL_DECLARED_TOOLS
    assert "prove_audit" in ALL_DECLARED_TOOLS
    assert "state_check" in ALL_DECLARED_TOOLS
    assert _sha256(REPO_ROOT / "skills" / "formal-verify" / "SKILL.md") == _sha256(
        BENCH_ROOT / "skills_overlay" / "formal-verify" / "SKILL.md"
    )
    assert _sha256(REPO_ROOT / "specialists" / "_shared" / "PROVE.md") == _sha256(
        BENCH_ROOT / "prompts" / "prove_beat_fragment.md"
    )
    review_text = (REPO_ROOT / "skills" / "formal-review" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "## 第三轴：Model & Minimality（模型与最简性，按风险档适用）" in review_text
    arm_a_review = Path("/Users/user/.nika/worktrees/exp-arm-a/skills/formal-review/SKILL.md")
    if arm_a_review.is_file():
        assert _sha256(REPO_ROOT / "skills" / "formal-review" / "SKILL.md") == _sha256(
            arm_a_review
        )


# 6. bench_adapter registers real tools + write interception for sandbox runner
async def test_bench_adapter_registers_real_tools_and_gates(tmp_path: Path) -> None:
    reg = ToolRegistry()
    trace: list[str] = []
    ledger: dict[str, Any] = {}
    arm_cfg = json.loads(
        (BENCH_ROOT / "arms" / "arm_c_full_gates.json").read_text(encoding="utf-8")
    )
    register_bench_tools(reg, tmp_path, trace, arm_cfg=arm_cfg, ledger=ledger)
    names = {s.name for s in reg.catalog()}
    assert {"spec_card", "state_check", "prove_audit"} <= names

    import asyncio

    payload = {**_spec_payload(), "task_id": "bench_task"}
    res = await reg.execute(
        ToolCall("sc_1", "spec_card", json.dumps(payload)),
        payload,
        session_id="s_bench",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert isinstance(res, Completed) and res.is_error is False
    assert (tmp_path / ".nika" / "specs" / "bench_task.json").is_file()
    assert any("spec_card" in entry for entry in trace)


# 7. /prove guard enforces Frame (spec_card) before writes and Close (prove_audit)
async def test_prove_guard_enforces_frame_and_close_beats(tmp_path: Path) -> None:
    from nika.core.tools import NikaToolRuntime
    from nika.formal.gates import install_prove_guard

    runtime = NikaToolRuntime()
    keeper = install_prove_guard(runtime, tmp_path)
    keeper.mark_prove_task("task_prove_guard")

    blocked_write = keeper.pre_tool_gate(
        "write", {"path": "a.py", "content": "x = 1\n"}, "task_prove_guard"
    )
    assert blocked_write.startswith("PROVE_FRAME_REQUIRED")

    med_card = _spec_payload("medium")
    med_card["scope"] = {"entrypoints": ["a.py"]}
    med_card["optimality_contract"]["level"] = "trace"
    run_spec_card({**med_card, "task_id": "task_prove_guard"}, root=tmp_path)
    assert keeper.pre_tool_gate(
        "write", {"path": "a.py", "content": "x = 1\n"}, "task_prove_guard"
    ) == ""
    blocked_close = keeper.pre_tool_gate(
        "report_task", {"status": "done"}, "task_prove_guard"
    )
    assert blocked_close.startswith("PROVE_CLOSE_REQUIRED")

    (tmp_path / "tests").mkdir(exist_ok=True)
    (tmp_path / "tests" / "test_formal_watch.py").write_text(
        "def test_small_fix():\n    assert True\n", encoding="utf-8"
    )
    keeper.record_measurements("task_prove_guard", {"loc": 1, "e2e_ms": 1})
    audited = run_prove_audit({"task_id": "task_prove_guard"}, root=tmp_path)
    assert audited["ok"] is True
    assert keeper.pre_tool_gate(
        "report_task", {"status": "done"}, "task_prove_guard"
    ) == ""
