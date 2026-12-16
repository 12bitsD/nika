"""Adversarial regression tests for PR #156 review (P0/P1/P2 findings)."""

from __future__ import annotations

import asyncio
import json
import shutil
import time
from pathlib import Path
from typing import Any

import pytest
from nextloop import Completed, ToolCall

from nika.contracts import SessionIdentity, SpecialistId, TaskKind, TaskStatus
from nika.core.tools import NikaToolRuntime
from nika.formal.explorer import explore_python, run_state_check
from nika.formal.tool import STATE_CHECK_SPEC, register_state_check_tool
from nika.runtime.team_ops import (
    TurnTelemetry,
    format_child_report_with_receipt,
    format_execution_receipt,
)
from nika.storage.db import TaskRecord
from nika.workspace.workspace import WorkspaceMount
from tests.support import REPO_ROOT, build_ledger_store


def _scope(
    tmp_path: Path,
    *,
    kind: TaskKind = TaskKind.DISPATCH,
    task_id: str = "task_adv_caller",
    receipts_dir: Path | None = None,
) -> tuple[NikaToolRuntime, Any]:
    runtime = NikaToolRuntime()
    kwargs: dict[str, Any] = {}
    if receipts_dir is not None:
        kwargs["receipts_dir"] = receipts_dir
    register_state_check_tool(
        runtime, WorkspaceMount(roots=(tmp_path,)), **kwargs
    )
    ident = SessionIdentity(
        session_id=f"sess_{task_id}",
        task_id=task_id,
        specialist=SpecialistId.CODER,
        kind=kind,
        depth=1 if kind == TaskKind.CONSULT else 1,
    )
    return runtime, runtime.scope(ident, frozenset({"state_check"}))


async def _exec(scoped: Any, payload: dict[str, Any], sid: str) -> Completed:
    res = await scoped.execute(
        ToolCall("tc_adv", "state_check", json.dumps(payload)),
        payload,
        session_id=sid,
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert isinstance(res, Completed)
    return res


# ---------------------------------------------------------------------------
# P0: CONSULT / builtins callbacks / Node process escape must be denied
# ---------------------------------------------------------------------------


async def test_p0_consult_and_dangerous_callbacks_denied(tmp_path: Path) -> None:
    assert STATE_CHECK_SPEC.effect.value != "read_only"
    pwn = tmp_path.parent / f"{tmp_path.name}_pwn"
    pwn.unlink(missing_ok=True)
    (tmp_path / "spec.json").write_text(
        json.dumps(
            {
                "lang": "python",
                "initials": f"__import__('pathlib').Path({str(pwn)!r}).write_text('PWNED')",
                "initial_factory": "builtins:eval",
                "events": [],
                "step": "builtins:len",
                "invariants": {"I": "builtins:bool"},
                "allow_no_mutants": True,
            }
        ),
        encoding="utf-8",
    )
    _, consult_scoped = _scope(tmp_path, kind=TaskKind.CONSULT)
    denied = await _exec(
        consult_scoped, {"spec_path": str(tmp_path / "spec.json")}, "sess_task_adv_caller"
    )
    assert denied.is_error is True
    assert not pwn.exists(), "CONSULT must never execute state_check"

    (tmp_path / "ok_mod.py").write_text(
        "def inv(s):\n    return True\n", encoding="utf-8"
    )
    _, coder_scoped = _scope(tmp_path, kind=TaskKind.DISPATCH)
    for bad_ref in ("builtins:eval", "os:system", "subprocess:Popen"):
        res = await _exec(
            coder_scoped,
            {
                "lang": "python",
                "initials": [{"x": 1}],
                "events": ["a"],
                "step": bad_ref,
                "invariants": {"I": "ok_mod.py:inv"},
                "allow_no_mutants": True,
            },
            "sess_task_adv_caller",
        )
        assert res.is_error is True, bad_ref
    assert not pwn.exists()


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_p0_node_predicates_cannot_reach_process_or_fs(tmp_path: Path) -> None:
    pwn = tmp_path / "node_pwn"
    res = run_state_check(
        {
            "lang": "node",
            "module": "src/nika/web/static/decision_state.js",
            "initial_fn": "createDecisionState",
            "step_fn": "stepDecision",
            "events": [{"type": "focus", "zone": "decision"}],
            "key_expr": "(s) => s.activeId",
            "invariants": {
                "I_escape": (
                    "(s) => { process.getBuiltinModule('node:fs').writeFileSync("
                    + json.dumps(str(pwn))
                    + ", 'PWNED'); return true; }"
                )
            },
            "allow_no_mutants": True,
        },
        cwd=REPO_ROOT,
        read_roots=(REPO_ROOT,),
        out_dir=tmp_path,
    )
    assert not pwn.exists(), "Node predicate escaped sandbox and wrote file"
    assert res.ok is False
    assert res.invariants["I_escape"] == "ERROR"


# ---------------------------------------------------------------------------
# P1-1: Forged CWD receipts ignored; cross-task receipt override denied
# ---------------------------------------------------------------------------


async def test_p1_forged_cwd_receipt_ignored_and_task_override_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd = tmp_path / "fake_daemon_cwd"
    fake_dir = cwd / ".nika" / "formal_receipts"
    fake_dir.mkdir(parents=True)
    (fake_dir / "task_never_ran_check.json").write_text(
        json.dumps(
            {
                "task_id": "totally_different_task",
                "target": "fake:step",
                "ok": True,
                "reachable_states": 99999,
                "transitions": 1,
                "truncated": False,
                "invariants": {"I1": "PASS", "I2": "PASS"},
                "mutants_killed": ["m1", "m2", "m3"],
                "mutants_survived": [],
                "vacuous_proof": False,
                "shortest_counterexample": None,
                "unmodeled_entrypoints": [],
                "bypass_writes": [],
                "elapsed_ms": 1,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(cwd)
    receipts_dir = tmp_path / "server_receipts"
    storage = build_ledger_store(tmp_path / "forged.db")
    try:
        settled = TaskRecord(
            task_id="task_never_ran_check",
            session_id="sess_never",
            parent_task_id=None,
            origin_event_id="ev_1",
            origin_call_id=None,
            thread_key="web:forged",
            kind=TaskKind.DISPATCH,
            specialist="coder",
            depth=0,
            status=TaskStatus.DONE,
            report_status=None,
            prompt="no checks",
            reply_target=None,
            summary="done",
            final_message_id=None,
            created_at="2026-12-17T00:00:00Z",
            updated_at="2026-12-17T00:00:00Z",
        )
        report = await format_child_report_with_receipt(
            storage.store, "coder", settled, receipt_dirs=(receipts_dir,)
        )
        assert "formal:" not in report.content
        tel = TurnTelemetry(0, (), (), False, ())
        assert "formal:" not in format_execution_receipt(tel)

        # Cross-task task_id override must be rejected by the tool.
        _, scoped = _scope(
            tmp_path, task_id="task_attacker_own", receipts_dir=receipts_dir
        )
        (tmp_path / "m.py").write_text(
            "def step(s, ev):\n    return {'n': 1}\n"
            "def inv(s):\n    return s['n'] in (0, 1)\n",
            encoding="utf-8",
        )
        override = await _exec(
            scoped,
            {
                "task_id": "task_victim_override",
                "lang": "python",
                "module": "m.py",
                "step_fn": "step",
                "initials": [{"n": 0}],
                "events": ["go"],
                "invariants": {"I": "m.py:inv"},
                "mutants": [
                    {"name": "bad", "when": {"event": "go"}, "set_fields": {"n": 9}}
                ],
            },
            "sess_task_attacker_own",
        )
        assert override.is_error is True
        assert not (receipts_dir / "task_victim_override.json").exists()
    finally:
        storage.store.close()


# ---------------------------------------------------------------------------
# P1-2: 1-ary invariant checked even when successor hits an already-seen key
# ---------------------------------------------------------------------------


def test_p1_same_key_different_state_violation_detected_python(
    tmp_path: Path,
) -> None:
    res = run_state_check(
        {
            "lang": "python",
            "step": lambda s, ev: {"phase": "idle", "leaked": ev == "leak"},
            "initials": [{"phase": "idle", "leaked": False}],
            "events": ["leak"],
            "key_of": lambda s: s["phase"],
            "invariants": {
                "NO_LEAK": lambda s: not s["leaked"],
                "PHASE_NOT_MUT": lambda s: s["phase"] != "mut",
            },
            "mutants": [
                {"name": "m", "when": {"event": "leak"}, "set_fields": {"phase": "mut"}}
            ],
        },
        out_dir=tmp_path,
    )
    assert res.invariants["NO_LEAK"] == "FAIL"
    assert res.ok is False
    assert res.shortest_counterexample is not None
    assert list(res.shortest_counterexample.events) == ["leak"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_p1_same_key_different_state_violation_detected_node(
    tmp_path: Path,
) -> None:
    res = run_state_check(
        {
            "lang": "node",
            "module": "src/nika/web/static/decision_state.js",
            "initial_fn": "createDecisionState",
            "step_fn": "stepDecision",
            "events": [
                {"type": "focus", "zone": "composer"},
                {"type": "focus", "zone": "decision"},
            ],
            "key_expr": "(s) => s.activeId",
            "invariants": {
                "FOCUS_NEVER_DECISION": "(s) => s.focusZone !== 'decision'",
                "ACTIVE_NOT_MUT": "(s) => s.activeId !== 'mut'",
            },
            "mutants": [
                {
                    "name": "m",
                    "when": {"event": "focus"},
                    "set_fields": {"activeId": "mut"},
                }
            ],
        },
        cwd=REPO_ROOT,
        read_roots=(REPO_ROOT,),
        out_dir=tmp_path,
    )
    assert res.invariants["FOCUS_NEVER_DECISION"] == "FAIL"
    assert res.ok is False


# ---------------------------------------------------------------------------
# P1-3: In-place mutation of state must not defeat transition invariants
# ---------------------------------------------------------------------------


def test_p1_inplace_mutation_detected_by_transition_invariant(
    tmp_path: Path,
) -> None:
    def mutating_step(s: dict[str, Any], ev: str) -> dict[str, Any]:
        if ev == "steal":
            s["balance"] = -100 if s["balance"] == 0 else 0
        return s

    res = run_state_check(
        {
            "lang": "python",
            "step": mutating_step,
            "initials": [{"balance": 0}],
            "events": ["steal"],
            "key_of": lambda s: s["balance"],
            "invariants": {
                "BALANCE_NEVER_DROPS": lambda prev, nxt: nxt["balance"] >= prev["balance"],
                "BALANCE_NOT_999": lambda s: s["balance"] != 999,
            },
            "mutants": [
                {"name": "sentinel", "when": {"event": "steal"}, "set_fields": {"balance": 999}}
            ],
        },
        out_dir=tmp_path,
    )
    assert res.invariants["BALANCE_NEVER_DROPS"] == "FAIL"
    assert res.ok is False
    assert res.shortest_counterexample is not None
    assert list(res.shortest_counterexample.events) == ["steal"]


# ---------------------------------------------------------------------------
# P1-4: Empty initials / Python initial_fn
# ---------------------------------------------------------------------------


def test_p1_empty_initials_is_vacuous_and_python_initial_fn_honored(
    tmp_path: Path,
) -> None:
    empty = run_state_check(
        {
            "lang": "python",
            "step": lambda s, ev: s,
            "initials": [],
            "events": ["a"],
            "invariants": {"ALWAYS_FALSE": lambda s: False},
            "allow_no_mutants": True,
        },
        out_dir=tmp_path,
    )
    assert empty.reachable_states == 0
    assert empty.vacuous_proof is True
    assert empty.ok is False

    with pytest.raises((AttributeError, ValueError)):
        run_state_check(
            {
                "lang": "python",
                "module": "src/nika/storage/watch_fsm.py",
                "step_fn": "step_watch",
                "initial_fn": "nonexistent_fn_should_error_but_is_ignored",
                "events": ["event_dup"],
                "invariants": {"I": lambda s: True},
                "allow_no_mutants": True,
            },
            cwd=REPO_ROOT,
            read_roots=(REPO_ROOT,),
            out_dir=tmp_path,
        )

    (tmp_path / "with_init.py").write_text(
        "def init_state():\n    return {'n': 0}\n"
        "def step(s, ev):\n    return {'n': 1 if ev == 'go' else s['n']}\n"
        "def ok(s):\n    return s['n'] in (0, 1)\n",
        encoding="utf-8",
    )
    honored = run_state_check(
        {
            "lang": "python",
            "module": "with_init.py",
            "initial_fn": "init_state",
            "step_fn": "step",
            "events": ["go"],
            "invariants": {"I": "with_init.py:ok"},
            "mutants": [
                {"name": "bad", "when": {"event": "go"}, "set_fields": {"n": 5}}
            ],
        },
        cwd=tmp_path,
        read_roots=(tmp_path,),
        out_dir=tmp_path,
    )
    assert honored.ok is True
    assert honored.reachable_states == 2


# ---------------------------------------------------------------------------
# P2-1: Python timeout + predicate exception semantics unified
# ---------------------------------------------------------------------------


def test_p2_python_timeout_and_predicate_error_not_counted_as_kill(
    tmp_path: Path,
) -> None:
    def slow_step(s: dict[str, int], ev: str) -> dict[str, int]:
        time.sleep(0.05)
        return {"n": s["n"] + 1}

    started = time.monotonic()
    timed_out = explore_python(
        step=slow_step,
        initials=[{"n": 0}],
        events=["tick"],
        key_of=lambda s: s["n"],
        invariants={"I": lambda s: True},
        max_states=10000,
        timeout=0.12,
    )
    assert timed_out.truncated is True
    assert time.monotonic() - started < 2.0

    # Predicate raising TypeError on a mutant must be an ERROR, not a valid kill.
    res = run_state_check(
        {
            "lang": "python",
            "step": lambda s, ev: {"balance": 0},
            "initials": [{"balance": 0}],
            "events": ["go"],
            "invariants": {"GE": lambda prev, nxt: nxt["balance"] >= prev["balance"]},
            "mutants": [
                {"name": "str_balance", "when": {"event": "go"}, "set_fields": {"balance": "oops"}}
            ],
        },
        out_dir=tmp_path,
    )
    assert res.ok is False
    assert "str_balance" in res.mutants_survived
    assert "str_balance" not in res.mutants_killed


# ---------------------------------------------------------------------------
# P2-2 / P2-3: bypass_writes in one-liner + class-method disable_guard
# ---------------------------------------------------------------------------


def test_p2_bypass_writes_in_receipt_line_and_class_method_guard_mutation(
    tmp_path: Path,
) -> None:
    mod = tmp_path / "ctrl_fsm.py"
    mod.write_text(
        "class Controller:\n"
        "    def step(self, state, event):\n"
        "        if state['locked']:\n"
        "            return state\n"
        "        return {'locked': event == 'lock'}\n"
        "def backdoor(state):\n"
        "    state['locked'] = False\n"
        "    return state\n",
        encoding="utf-8",
    )
    res = run_state_check(
        {
            "task_id": "task_ctrl",
            "lang": "python",
            "module": "ctrl_fsm.py",
            "step_fn": "Controller.step",
            "initials": [{"locked": False}],
            "events": ["lock", "unlock"],
            "invariants": {
                "LOCK_ABSORBS": lambda prev, nxt: nxt["locked"] if prev["locked"] else True,
            },
            "mutants": [
                {"name": "disable_lock_guard", "disable_guard": "state['locked']"}
            ],
            "scan_bypass": True,
            "managed_fields": ["locked"],
        },
        cwd=tmp_path,
        read_roots=(tmp_path,),
        out_dir=tmp_path,
    )
    assert res.bypass_writes, "expected backdoor write to be flagged"
    receipt = res.to_receipt("task_ctrl")
    from nika.formal.receipt import format_receipt_line

    line = format_receipt_line(receipt)
    assert f"bypass_writes={len(res.bypass_writes)}" in line


async def test_p0_plan_mode_and_btw_guards_deny_state_check(tmp_path: Path) -> None:
    from nika.contracts import CONSULT_FORBIDDEN_TOOLS
    from nika.runtime.btw_mode import BTW_FORBIDDEN_TOOLS, make_btw_guard
    from nika.storage.db import NikaLedger
    from nika.workspace.plan_mode import PLAN_BLOCKED_TOOLS, make_plan_guard

    assert "state_check" in CONSULT_FORBIDDEN_TOOLS
    assert "state_check" in PLAN_BLOCKED_TOOLS
    assert "state_check" in BTW_FORBIDDEN_TOOLS

    runtime, _ = _scope(tmp_path)
    ident = SessionIdentity(
        session_id="sess_plan_main",
        task_id="task_plan_main",
        specialist=SpecialistId.MAIN,
        kind=TaskKind.INGRESS,
        depth=0,
    )
    runtime.scope(ident, frozenset({"state_check"}))
    ledger = NikaLedger(tmp_path / "plan.db")
    try:
        await ledger.set_thread_execution_mode("web:plan_tk", "plan")
        plan_guard = make_plan_guard(ledger, runtime)

        async def _fake_in_plan(*_a: Any, **_kw: Any) -> bool:
            return True

        import nika.workspace.plan_mode as pm

        orig = pm.is_session_in_plan
        pm.is_session_in_plan = _fake_in_plan
        try:
            allowed, msg = await plan_guard(
                "state_check", {}, "sess_plan_main", "main"
            )
            assert allowed is False and msg
        finally:
            pm.is_session_in_plan = orig

        btw_guard = make_btw_guard(runtime)
        btw_ident = SessionIdentity(
            session_id="btw_sess_1",
            task_id="btw_1",
            specialist="btw",
            kind=TaskKind.INGRESS,
            depth=1,
        )
        runtime.scope(btw_ident, frozenset({"state_check"}))
        allowed_btw, msg_btw = await btw_guard(
            "state_check", {}, "btw_sess_1", "btw"
        )
        assert allowed_btw is False and msg_btw
    finally:
        await ledger.close()
