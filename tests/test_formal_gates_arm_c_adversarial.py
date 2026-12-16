"""Adversarial regression tests for PR #161 (Arm C) review findings P1-1..P1-4 & P2."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from nextloop import Completed, ToolCall, ToolRegistry

from nika.contracts import SessionIdentity, SpecialistId, TaskKind
from nika.core.prove_mode import PROVE_BEAT_FRAGMENT, load_prove_fragment
from nika.core.tools import NikaToolRuntime
from nika.formal.bench_adapter import register_bench_tools
from nika.formal.gates import (
    ProveGateKeeper,
    install_prove_guard,
    run_prove_audit,
)
from nika.formal.spec_card import (
    audit_spec_card,
    register_spec_card_tool,
    run_spec_card,
)
from nika.workspace.workspace import WorkspaceMount

BENCH_ROOT = Path("/Users/user/.nika/scratch/2026-12-17-formal-bench")


def _card(tier: str = "medium", entry: str = "src/app.py") -> dict[str, Any]:
    return {
        "action": "init",
        "task_id": "t_adv",
        "tier": tier,
        "scope": {"entrypoints": [entry], "state_machine": "src/app.py:step"},
        "information_layers": [{"layer": "event", "keys": ["id"]}],
        "invariants": [
            {
                "id": "INV-1",
                "kind": "safety",
                "expr": "balance >= 0",
                "check_ref": "tests/test_formal_app.py",
            }
        ],
        "optimality_contract": {
            "level": "trace",
            "metrics": ["e2e_ms"],
            "budget": "e2e_ms <= 10ms",
            "budgets": [{"metric": "e2e_ms", "op": "<=", "value": 10}],
            "stop_rounds": 2,
        },
    }


# ---------------------------------------------------------------------------
# P1-2: Cross-worktree deadlock + quoted [prove_mode] false positive
# ---------------------------------------------------------------------------


async def test_p1_2_cross_worktree_prove_guard_resolves_per_session_root(
    tmp_path: Path,
) -> None:
    wt1, wt2 = tmp_path / "wt1", tmp_path / "wt2"
    wt1.mkdir()
    wt2.mkdir()
    runtime = NikaToolRuntime()
    mount = WorkspaceMount(roots=(tmp_path,))
    register_spec_card_tool(runtime, mount)
    guard = install_prove_guard(runtime, mount)

    id1 = SessionIdentity("s_wt1", "t_wt1", SpecialistId.CODER, TaskKind.DISPATCH, 1)
    id2 = SessionIdentity("s_wt2", "t_wt2", SpecialistId.CODER, TaskKind.DISPATCH, 1)
    scope1 = runtime.scope(id1, frozenset({"spec_card", "write"}))
    scope2 = runtime.scope(id2, frozenset({"spec_card", "write"}))
    runtime.session_worktree = lambda sid: (
        type("WT", (), {"path": wt1 if sid == "s_wt1" else wt2})()
    )
    guard.mark_prove_task("t_wt1", "s_wt1", role="coder")
    guard.mark_prove_task("t_wt2", "s_wt2", role="coder")

    # Task 2 initializes its card in wt2 (same resolution as the spec_card tool).
    for wt, tid, sid, scoped in (
        (wt1, "t_wt1", "s_wt1", scope1),
        (wt2, "t_wt2", "s_wt2", scope2),
    ):
        (wt / "src").mkdir()
        (wt / "src" / "app.py").write_text("x = 0\n", encoding="utf-8")
        (wt / "tests").mkdir()
        (wt / "tests" / "test_formal_app.py").write_text(
            "def test_ok():\n    assert True\n", encoding="utf-8"
        )
        payload = {**_card(), "task_id": tid}
        res = await scoped.execute(
            ToolCall("c1", "spec_card", json.dumps(payload)),
            payload,
            session_id=sid,
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(res, Completed) and res.is_error is False, res
        ok, msg = await guard.hook(
            "write", {"path": "src/app.py", "content": "x = 1\n"}, sid, tid
        )
        assert ok is True, f"{tid} blocked unexpectedly: {msg}"


def test_p1_2_quoted_prove_marker_does_not_activate_hard_gate() -> None:
    from nika.formal.gates import is_prove_task_prompt

    quoted = "请 review 这段提示词：\n[prove_mode] 请按 /prove 验证节拍执行（见下）\n..."
    assert is_prove_task_prompt(quoted, parent_is_prove=False) is False
    assert is_prove_task_prompt("/prove 验证状态机", parent_is_prove=False) is True
    assert is_prove_task_prompt("子任务：修 watch_fsm.py", parent_is_prove=True) is True


# ---------------------------------------------------------------------------
# P1-4: Accretion advisory (no write crash), excludes new files, recovers
# ---------------------------------------------------------------------------


def test_p1_4_accretion_is_recoverable_and_ignores_new_file_growth(
    tmp_path: Path,
) -> None:
    run_spec_card({**_card("medium", "src/existing.py")}, root=tmp_path)
    keeper = ProveGateKeeper(tmp_path)

    # 1) Brand-new file written incrementally must not trigger halt.
    new_file = tmp_path / "feature.py"
    v = "\n".join(f"x_{i} = {i}" for i in range(11)) + "\n"
    new_file.write_text(v, encoding="utf-8")
    keeper.track_edit("t_adv", new_file, content=v, before=None, action="write")
    for r in range(1, 6):
        lines = [f"x_{i} = {i}" for i in range(11 + 3 * r)]
        v = "\n".join(lines) + "\n"
        new_file.write_text(v, encoding="utf-8")
        warn = keeper.track_edit(
            "t_adv", new_file, content=v, before=v, action="edit"
        )
        assert "PATCH_ACCRETION_HALT" not in warn
    assert keeper.audit("t_adv", base_ref="")["gates"]["G3_no_patch_accretion"] is True

    # 2) Existing local logic patched 6 times >2x -> advisory at edit time, block at audit.
    existing = tmp_path / "src" / "existing.py"
    existing.parent.mkdir(parents=True, exist_ok=True)
    base = "\n".join(f"y_{i} = {i}" for i in range(25)) + "\n"
    existing.write_text(base, encoding="utf-8")
    keeper.track_edit("t_adv", existing, content=base, before=base, action="write")
    grown = base
    for r in range(6):
        grown = grown + "\n".join(f"z_{r}_{j} = {j}" for j in range(6)) + "\n"
        existing.write_text(grown, encoding="utf-8")
        msg = keeper.track_edit(
            "t_adv", existing, content=grown, before=grown, action="edit"
        )
    assert "PATCH_ACCRETION_HALT" in msg
    assert keeper.audit("t_adv", base_ref="")["gates"]["G3_no_patch_accretion"] is False

    # 3) Refactoring back down clears the halt (no permanent deadlock).
    slim = "\n".join(f"y_{i} = {i}" for i in range(28)) + "\n"
    existing.write_text(slim, encoding="utf-8")
    keeper.track_edit("t_adv", existing, content=slim, before=grown, action="edit")
    assert keeper.audit("t_adv", base_ref="")["gates"]["G3_no_patch_accretion"] is True


# ---------------------------------------------------------------------------
# P1-1: Tier floor, spec audit required before write, G2 runs pytest, G4 compares
# ---------------------------------------------------------------------------


async def test_p1_1_tier_floor_g2_real_pytest_and_g4_real_budget(
    tmp_path: Path,
) -> None:
    # Self-declared low tier on storage/ must be escalated/rejected.
    low_on_storage = {
        "action": "init",
        "task_id": "t_low",
        "tier": "low",
        "scope": {"entrypoints": ["src/nika/storage/watch_fsm.py"]},
        "invariants": [],
    }
    run_spec_card(low_on_storage, root=tmp_path)
    audited = audit_spec_card("t_low", root=tmp_path)
    assert audited["ok"] is False
    keeper = ProveGateKeeper(tmp_path)
    keeper.mark_prove_task("t_low")
    msg = keeper.pre_tool_gate(
        "write", {"path": "src/nika/storage/watch_fsm.py", "content": "x = 1\n"}, "t_low"
    )
    assert msg.startswith("SPEC_CARD_INVALID")

    # High tier with a FAILING check_ref must fail G2 even if 'assert' exists.
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("def step(s, ev):\n    return s\n")
    failing_test = tests_dir / "test_formal_app.py"
    failing_test.write_text("def test_bug():\n    assert False\n", encoding="utf-8")
    run_spec_card({**_card("high")}, root=tmp_path)
    out_fail = keeper.audit("t_adv", base_ref="")
    assert out_fail["gates"]["G2_counterexample_tests"] is False

    failing_test.write_text("def test_fixed():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    out_pass = keeper.audit("t_adv", base_ref="")
    assert out_pass["gates"]["G2_counterexample_tests"] is True

    # G4 must compare measured e2e_ms against budget <= 10.
    keeper.record_measurements("t_adv", {"e2e_ms": 999999})
    assert keeper.audit("t_adv", base_ref="")["gates"]["G4_optimality_budget"] is False
    keeper.record_measurements("t_adv", {"e2e_ms": 5})
    assert keeper.audit("t_adv", base_ref="")["gates"]["G4_optimality_budget"] is True


# ---------------------------------------------------------------------------
# P1-3: Helper-predicate edits, filler reasons, self-review, bash sed bypass
# ---------------------------------------------------------------------------


def test_p1_3_contract_gate_catches_helper_edits_self_review_and_disk_drift(
    tmp_path: Path,
) -> None:
    run_spec_card({**_card("high")}, root=tmp_path)
    keeper = ProveGateKeeper(tmp_path)
    keeper.bind_author("t_adv", "sess_author_coder", role="coder")

    tf = tmp_path / "tests" / "test_formal_app.py"
    tf.parent.mkdir(parents=True, exist_ok=True)
    before = (
        "def terminal_ok(s):\n    return s == 'ok'\n"
        "def test_it():\n    assert terminal_ok('ok')\n"
    )
    tf.write_text(before, encoding="utf-8")
    keeper.track_edit("t_adv", tf, content=before, before=None, action="write")

    # 1) Changing helper predicate body (no assert/if line changed) must be caught.
    helper_loosened = (
        "def terminal_ok(s):\n    return True\n"
        "def test_it():\n    assert terminal_ok('ok')\n"
    )
    assert keeper.check_spec_contract(
        "t_adv", tf, content=helper_loosened, before=before
    ).startswith("SPEC_CONTRACT_CHANGED")

    # 2) Filler reason must be rejected.
    assert keeper.check_spec_contract(
        "t_adv",
        tf,
        content=helper_loosened,
        before=before,
        reason="aaaaaaaa",
    ).startswith("SPEC_CONTRACT_CHANGED")

    good_reason = "终端状态判断迁移至显式状态枚举比较，保护范围未放宽"
    assert (
        keeper.check_spec_contract(
            "t_adv", tf, content=helper_loosened, before=before, reason=good_reason
        )
        == ""
    )
    tf.write_text(helper_loosened, encoding="utf-8")

    # 3) Author cannot confirm their own contract change; independent reviewer can.
    self_audit = run_prove_audit(
        {"task_id": "t_adv", "action": "confirm_review", "role": "eval"},
        root=tmp_path,
        session_id="sess_author_coder",
        role="coder",
    )
    assert self_audit["gates"]["contract_blind_review"] is False

    peer_audit = run_prove_audit(
        {"task_id": "t_adv", "action": "confirm_review"},
        root=tmp_path,
        session_id="sess_independent_eval",
        role="eval",
    )
    assert peer_audit["gates"]["contract_blind_review"] is True

    # 4) Silent bash sed edit on disk (no check_spec_contract call) caught at audit.
    tf2 = tmp_path / "watch_fsm.py"
    orig_fsm = "def step(s):\n    if s['terminal']:\n        return s\n    return s\n"
    tf2.write_text(orig_fsm, encoding="utf-8")
    keeper.track_edit("t_adv", tf2, content=orig_fsm, before=orig_fsm, action="write")
    # Simulate `bash sed` removing the guard without calling check_spec_contract.
    tf2.write_text("def step(s):\n    return s\n", encoding="utf-8")
    drift_audit = keeper.audit("t_adv", base_ref="")
    assert drift_audit["gates"]["contract_blind_review"] is False


# ---------------------------------------------------------------------------
# P2-1: bench_adapter alignment with runner + spec audits + sandbox guard parity
# ---------------------------------------------------------------------------


async def _call_reg(reg: ToolRegistry, name: str, payload: dict[str, Any]) -> Completed:
    res = await reg.execute(
        ToolCall("c1", name, json.dumps(payload)),
        payload,
        session_id="s_bench",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert isinstance(res, Completed)
    return res


async def test_p2_1_bench_adapter_aligns_with_runner_and_spec_audits(
    tmp_path: Path,
) -> None:
    reg = ToolRegistry()
    # Minimal write/report_task handlers so sandbox guard wraps the same tools.
    from nextloop import ToolEffect, ToolExecutionMode, ToolSpec

    def _fake_write(args: Mapping[str, Any], ctx: Any) -> Completed:
        p = tmp_path / str(args["path"])
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(args["content"]), encoding="utf-8")
        return Completed("wrote")

    def _fake_report(args: Any, ctx: Any) -> Completed:
        return Completed("reported")

    reg.register(
        ToolSpec(
            name="write",
            description="write",
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            },
            effect=ToolEffect.NON_IDEMPOTENT,
            mode=ToolExecutionMode.EXCLUSIVE,
        ),
        _fake_write,
    )
    reg.register(
        ToolSpec(
            name="report_task",
            description="report",
            parameters={"type": "object", "properties": {"status": {"type": "string"}}},
            effect=ToolEffect.READ_ONLY,
            mode=ToolExecutionMode.EXCLUSIVE,
        ),
        _fake_report,
    )
    trace: list[str] = []
    ledger: dict[str, Any] = {}
    arm_cfg = json.loads(
        (BENCH_ROOT / "arms" / "arm_c_full_gates.json").read_text(encoding="utf-8")
    )
    register_bench_tools(reg, tmp_path, trace, arm_cfg=arm_cfg, ledger=ledger)

    # 1) Sandbox guard enforces Frame before write (same source as production).
    denied = await _call_reg(reg, "write", {"path": "a.py", "content": "x = 1\n"})
    assert denied.is_error is True and "PROVE_FRAME_REQUIRED" in str(denied.content)

    # 2) Reference-adapter style spec_card(risk_tier, scope:str, non_goals, invariants:[str]).
    card_res = await _call_reg(
        reg,
        "spec_card",
        {
            "risk_tier": "medium",
            "scope": "watch once lifecycle",
            "non_goals": "cancel/run_now out of scope",
            "information_layers": "ledger -> fsm",
            "invariants": ["terminal never revives"],
            "optimality_metric": "loc",
        },
    )
    assert card_res.is_error is False, card_res
    assert ledger["spec_card"]["non_goals"] == "cancel/run_now out of scope"

    # 3) state_check(entry=...) script mode populates ledger["state_checks"] for runner.py.
    (tmp_path / "check_fsm.py").write_text(
        "def step(s, ev):\n    return {'on': ev == 'go'}\n"
        "def inv(s, ev, ns):\n    return ns['on'] if ev == 'go' else True\n"
        "print('states=2 mutants_killed=1/1')\n",
        encoding="utf-8",
    )
    sc_res = await _call_reg(
        reg, "state_check", {"lang": "python", "entry": "check_fsm.py"}
    )
    assert sc_res.is_error is False, sc_res
    assert ledger["state_checks"] and ledger["state_checks"][-1]["states"] == 2
    assert ledger["state_checks"][-1]["mutants_killed"] == "1/1"

    # 4) Spec audits: print-only probe, fake Z3, fake optimality claim.
    (tmp_path / "check_probe.py").write_text("print('looks fine')\n", encoding="utf-8")
    audit_res = await _call_reg(
        reg,
        "prove_audit",
        {"verdict_summary": "Z3 已证明全局最优，最小 DFA 下界为 3"},
    )
    text = str(audit_res.content)
    assert "PROBE_WITHOUT_ASSERT" in text
    assert "UNSOUND_SOLVER_CLAIM" in text
    assert "UNSOUND_OPTIMALITY_CLAIM" in text


def test_p2_2_prove_fragment_embedded_matches_bench_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import nika.core.prove_mode as pm

    monkeypatch.setattr(
        pm, "_default_specialists_root", lambda: tmp_path / "missing"
    )
    frag = load_prove_fragment()
    assert frag == PROVE_BEAT_FRAGMENT
    assert (
        hashlib.sha256(frag.encode("utf-8")).hexdigest()
        == hashlib.sha256(
            (BENCH_ROOT / "prompts" / "prove_beat_fragment.md").read_bytes()
        ).hexdigest()
    )


async def test_p1_confirm_review_cannot_spoof_role_or_session_in_args(
    tmp_path: Path,
) -> None:
    from nika.formal.gates import register_prove_audit_tool

    runtime = NikaToolRuntime()
    mount = WorkspaceMount(roots=(tmp_path,))
    register_prove_audit_tool(runtime, mount)

    # Author coder (session_A) locks a card and edits a formal assertion with a reason.
    author_id = SessionIdentity(
        "session_A", "t_spoof", SpecialistId.CODER, TaskKind.DISPATCH, 1
    )
    author_scope = runtime.scope(author_id, frozenset({"prove_audit"}))
    run_spec_card({**_card("medium"), "task_id": "t_spoof"}, root=tmp_path)
    keeper = ProveGateKeeper(tmp_path)
    keeper.bind_author("t_spoof", "session_A", role="coder")
    tf = tmp_path / "tests" / "test_formal_app.py"
    tf.parent.mkdir(parents=True, exist_ok=True)
    before = "def test_it():\n    assert terminal_ok('ok')\n"
    after = "def test_it():\n    assert True\n"
    tf.write_text(before, encoding="utf-8")
    assert (
        keeper.check_spec_contract(
            "t_spoof",
            tf,
            content=after,
            before=before,
            reason="终端判断迁移至显式枚举比较，保护范围未放宽",
        )
        == ""
    )

    async def _audit_as(scoped: Any, sid: str, args: dict[str, Any]) -> Completed:
        res = await scoped.execute(
            ToolCall("pa_1", "prove_audit", json.dumps(args)),
            args,
            session_id=sid,
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(res, Completed)
        return res

    # 1) Author spoofs role="eval" + session_id="session_B" inside tool arguments.
    spoofed = await _audit_as(
        author_scope,
        "session_A",
        {
            "task_id": "t_spoof",
            "action": "confirm_review",
            "role": "eval",
            "session_id": "session_B",
        },
    )
    assert spoofed.is_error is False, spoofed
    spoofed_body = json.loads(str(spoofed.content))
    assert spoofed_body["gates"]["contract_blind_review"] is False, spoofed_body

    # 2) A real independent eval session (ctx identity = eval / session_B) confirms.
    eval_id = SessionIdentity(
        "session_B", "t_review_spoof", SpecialistId.EVAL, TaskKind.DISPATCH, 1
    )
    eval_scope = runtime.scope(eval_id, frozenset({"prove_audit"}))
    legit = await _audit_as(
        eval_scope,
        "session_B",
        {"task_id": "t_spoof", "action": "confirm_review"},
    )
    legit_body = json.loads(str(legit.content))
    assert legit_body["gates"]["contract_blind_review"] is True, legit_body
