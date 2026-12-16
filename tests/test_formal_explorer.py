"""Tests for the Arm B deterministic state_check explorer, mutation gate, and receipts."""

from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from nextloop import Completed, ToolCall

from nika.contracts import (
    ALL_DECLARED_TOOLS,
    SessionIdentity,
    SpecialistId,
    TaskKind,
    TaskStatus,
)
from nika.core.tools import NikaToolRuntime
from nika.formal.explorer import explore_python, run_state_check
from nika.formal.receipt import format_receipt_line, load_receipt
from nika.formal.tool import STATE_CHECK_SPEC, register_state_check_tool
from nika.runtime.team_ops import (
    TurnTelemetry,
    format_child_report_with_receipt,
    format_execution_receipt,
)
from nika.storage.db import TaskRecord
from nika.storage.watch_fsm import TERMINAL_WATCH_STATES, WatchSnapshot
from nika.workspace.workspace import WorkspaceMount
from tests.support import REPO_ROOT, build_ledger_store


def _tel() -> TurnTelemetry:
    return TurnTelemetry(
        steps=2,
        tool_counts=(("state_check", 1),),
        files_touched=(),
        bash_nonzero=False,
        wiki_revs=(),
    )


# ---------------------------------------------------------------------------
# 1. Python pure-function exhaustive BFS + shortest counterexample
# ---------------------------------------------------------------------------


def test_python_bfs_finds_shortest_counterexample() -> None:
    def step(state: dict[str, Any], event: str) -> dict[str, Any]:
        if event == "unlock":
            return {**state, "locked": False}
        if state["locked"]:
            return state
        if event == "inc":
            return {**state, "n": (state["n"] + 1) % 4}
        if event == "lock":
            return {**state, "locked": True}
        return state

    res = explore_python(
        step=step,
        initials=[{"n": 0, "locked": False}],
        events=["inc", "lock", "unlock"],
        key_of=lambda s: (s["n"], s["locked"]),
        invariants={"INV_bounded": lambda s: s["n"] < 3},
    )
    assert res.truncated is False
    assert res.invariants["INV_bounded"] == "FAIL"
    cex = res.shortest_counterexample
    assert cex is not None
    assert cex.invariant == "INV_bounded"
    assert list(cex.events) == ["inc", "inc", "inc"]
    assert res.reachable_states == 8  # n in 0..3 x locked in {False, True}


# ---------------------------------------------------------------------------
# 2. key_of deduplication avoids path explosion; max_states truncation fails closed
# ---------------------------------------------------------------------------


def test_key_of_deduplication_avoids_path_explosion_and_truncation_fails() -> None:
    def step(state: dict[str, int], event: str) -> dict[str, int]:
        if event == "tick":
            return {
                "phase": (state["phase"] + 1) % 4,
                "steps": state["steps"] + 1,
            }
        return state

    deduped = explore_python(
        step=step,
        initials=[{"phase": 0, "steps": 0}],
        events=["tick"],
        key_of=lambda s: s["phase"],
        invariants={"INV_ok": lambda s: True},
        max_states=100,
    )
    assert deduped.reachable_states == 4
    assert deduped.transitions == 4
    assert deduped.truncated is False

    exploded = explore_python(
        step=step,
        initials=[{"phase": 0, "steps": 0}],
        events=["tick"],
        key_of=lambda s: (s["phase"], s["steps"]),
        invariants={"INV_ok": lambda s: True},
        max_states=25,
    )
    assert exploded.truncated is True
    assert exploded.reachable_states == 25

    res = run_state_check(
        {
            "lang": "python",
            "step": step,
            "initials": [{"phase": 0, "steps": 0}],
            "events": ["tick"],
            "key_of": lambda s: (s["phase"], s["steps"]),
            "invariants": {"INV_ok": lambda s: True},
            "max_states": 25,
            "allow_no_mutants": True,
        }
    )
    assert res.truncated is True
    assert res.ok is False


# ---------------------------------------------------------------------------
# 3. Vacuous toy model + surviving mutant must FAIL
# ---------------------------------------------------------------------------


def test_vacuous_toy_model_and_surviving_mutant_fail_closed() -> None:
    def toy_step(state: dict[str, bool], event: str) -> dict[str, bool]:
        return state

    # Tautological invariant + no mutants -> vacuous FAIL
    no_mutants = run_state_check(
        {
            "lang": "python",
            "step": toy_step,
            "initials": [{"ok": True}],
            "events": ["noop"],
            "invariants": {"INV_tautology": lambda s: s["ok"] is True},
        }
    )
    assert no_mutants.ok is False
    assert no_mutants.vacuous_proof is True

    # One killed mutant + one surviving mutant -> still FAIL
    res = run_state_check(
        {
            "lang": "python",
            "step": toy_step,
            "initials": [{"ok": True}],
            "events": ["noop"],
            "invariants": {"INV_tautology": lambda s: s["ok"] is True},
            "mutants": [
                {
                    "name": "corrupt_ok",
                    "when": {"event": "noop"},
                    "set_fields": {"ok": False},
                },
                {"name": "harmless_noop", "when": {"event": "noop"}, "mode": "identity"},
            ],
        }
    )
    assert res.invariants["INV_tautology"] == "PASS"
    assert list(res.mutants_killed) == ["corrupt_ok"]
    assert list(res.mutants_survived) == ["harmless_noop"]
    assert res.vacuous_proof is True
    assert res.ok is False


# ---------------------------------------------------------------------------
# 4. Node bridge drives real decision_state.js and kills injected mutants
# ---------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_node_explores_real_decision_state_and_kills_mutants(
    tmp_path: Path,
) -> None:
    events = [
        {"type": "raise", "id": "a1", "taskId": "t1", "specialist": "coder", "seq": 1},
        {
            "type": "raise",
            "id": "a2",
            "taskId": "t2",
            "specialist": "eval",
            "seq": 2,
            "brief": {"scope": "dangerous_bash"},
        },
        {"type": "focus", "zone": "decision"},
        {"type": "focus", "zone": "composer"},
        {"type": "shortcut", "key": "Enter", "metaKey": True, "label": "cmd_enter"},
        {
            "type": "shortcut",
            "key": "Enter",
            "metaKey": True,
            "repeat": True,
            "zone": "decision",
            "label": "cmd_enter_repeat",
        },
        {"type": "decide", "decision": "approve"},
        {"type": "cycle", "delta": 1},
    ]
    res = run_state_check(
        {
            "task_id": "task_node_decision",
            "lang": "node",
            "module": "src/nika/web/static/decision_state.js",
            "initial_fn": "createDecisionState",
            "step_fn": "stepDecision",
            "initials": [],
            "events": events,
            "key_expr": (
                "(s) => JSON.stringify([s.items.map((i) => i.id), s.activeId,"
                " s.focusZone, s.resolvedOrder])"
            ),
            "invariants": {
                "D2_active_valid": (
                    "(s) => s.items.length === 0 ? s.activeId === '' : "
                    "s.items.some((i) => i.id === s.activeId)"
                ),
                "D3_composer_shortcut_safe": (
                    "(s, ev, ns) => !(ev.type === 'shortcut' && "
                    "(ev.zone || s.focusZone) !== 'decision') || "
                    "ns.resolved.length === s.resolved.length"
                ),
                "D4_no_overwrite_pending": (
                    "(s, ev, ns) => ev.type !== 'raise' || "
                    "s.items.every((old) => ns.items.some((i) => i.id === old.id))"
                ),
                "D7_repeat_ignored": (
                    "(s, ev, ns) => !(ev.type === 'shortcut' && ev.repeat) || "
                    "ns.resolved.length === s.resolved.length"
                ),
            },
            "mutants": [
                {
                    "name": "singleton_overwrite",
                    "step_expr": "(step) => (s, ev) => step(s, ev, { singleton: true })",
                },
                {
                    "name": "global_shortcut_hijack",
                    "step_expr": (
                        "(step) => (s, ev) => step(s, ev, { globalShortcut: true })"
                    ),
                },
                {
                    "name": "allow_key_repeat",
                    "step_expr": "(step) => (s, ev) => step(s, ev, { allowRepeat: true })",
                },
            ],
        },
        cwd=REPO_ROOT,
        read_roots=(REPO_ROOT,),
        out_dir=tmp_path,
    )
    assert res.ok is True, res
    assert res.truncated is False
    assert res.reachable_states >= 10
    assert set(res.mutants_killed) == {
        "singleton_overwrite",
        "global_shortcut_hijack",
        "allow_key_repeat",
    }
    assert res.mutants_survived == ()
    receipt = load_receipt(tmp_path / "formal_receipts" / "task_node_decision.json")
    assert receipt is not None
    assert receipt.ok is True
    assert receipt.target.endswith("decision_state.js:stepDecision")


# ---------------------------------------------------------------------------
# 5. Real Watch FSM (step_watch): terminal invariants + AST guard mutant + receipt
# ---------------------------------------------------------------------------


def test_watch_fsm_terminal_invariants_and_guard_mutation_receipt(
    tmp_path: Path,
) -> None:
    initials = [
        WatchSnapshot(
            state="sleeping",
            until_true=u,
            has_timer=ht,
            schedule_kind=sk,
        )
        for u in (False, True)
        for ht in (False, True)
        for sk in ("", "once", "cron")
    ]
    events = [
        "event_dup",
        "timer_tick",
        "event_new",
        "claim_wake",
        "settle_need_decision",
        "settle_done",
        "settle_failed",
        "evaluate_until",
        "human_decide",
        "pause",
        "resume",
        "rollback_wake",
        "orphan_lease",
        "boot_recover",
    ]

    def terminal_absorbing(s: WatchSnapshot, ev: str, ns: WatchSnapshot) -> bool:
        if s.state in TERMINAL_WATCH_STATES and ev != "resume":
            return ns.state == s.state and ns.lease == s.lease
        return True

    res = run_state_check(
        {
            "task_id": "task_watch_fsm",
            "lang": "python",
            "module": "src/nika/storage/watch_fsm.py",
            "step_fn": "step_watch",
            "state_of": lambda tr: tr.snap,
            "initials": initials,
            "events": events,
            "key_of": lambda s: (
                s.state,
                s.dirty,
                s.lease,
                s.until_true,
                s.fails,
                s.has_timer,
                s.schedule_kind,
                s.budget_exhausted,
                s.has_woken,
            ),
            "invariants": {
                "INV-1_terminal_no_running_lease": (
                    lambda s: s.state not in TERMINAL_WATCH_STATES
                    or s.lease != "running"
                ),
                "INV-2_active_has_lease": (
                    lambda s: s.state != "active" or s.lease == "running"
                ),
                "INV-3_terminal_absorbing": terminal_absorbing,
            },
            "mutants": [
                {
                    "name": "terminal_revival_guard_disabled",
                    "disable_guard": "state in TERMINAL_WATCH_STATES",
                },
                {
                    "name": "terminal_running_lease_leak",
                    "when": {"state": "done"},
                    "set_fields": {"lease": "running"},
                },
                {
                    "name": "premature_done_on_claim",
                    "when": {"event": "claim_wake"},
                    "set_fields": {"state": "done"},
                },
            ],
            "unmodeled_entrypoints": ["cancel", "run_now"],
        },
        cwd=REPO_ROOT,
        read_roots=(REPO_ROOT,),
        out_dir=tmp_path,
    )
    assert res.ok is True, res
    assert res.reachable_states >= 100
    assert res.truncated is False
    assert set(res.mutants_killed) == {
        "terminal_revival_guard_disabled",
        "terminal_running_lease_leak",
        "premature_done_on_claim",
    }
    assert res.mutants_survived == ()
    assert res.vacuous_proof is False

    receipt = load_receipt(tmp_path / "formal_receipts" / "task_watch_fsm.json")
    assert receipt is not None
    data = json.loads(
        (tmp_path / "formal_receipts" / "task_watch_fsm.json").read_text(
            encoding="utf-8"
        )
    )
    for key in (
        "target",
        "reachable_states",
        "transitions",
        "truncated",
        "invariants",
        "mutants_killed",
        "mutants_survived",
        "vacuous_proof",
        "shortest_counterexample",
        "unmodeled_entrypoints",
        "bypass_writes",
        "elapsed_ms",
    ):
        assert key in data, key
    assert receipt.unmodeled_entrypoints == ("cancel", "run_now")
    line = format_receipt_line(receipt)
    assert line.startswith(f"formal: {res.reachable_states} states | 3/3 inv | 3/3 mutants killed")
    assert "unmodeled=[cancel, run_now]" in line


def test_static_bypass_scan_reports_direct_managed_field_writes(
    tmp_path: Path,
) -> None:
    mod = tmp_path / "toy_fsm.py"
    mod.write_text(
        "def step(state, event):\n"
        "    if event == 'close':\n"
        "        return {**state, 'status': 'closed'}\n"
        "    return state\n"
        "def backdoor(state):\n"
        "    state['status'] = 'open'\n"
        "    return state\n",
        encoding="utf-8",
    )
    res = run_state_check(
        {
            "lang": "python",
            "module": str(mod),
            "step_fn": "step",
            "initials": [{"status": "open"}],
            "events": ["close"],
            "invariants": {"INV_closed_stays": lambda s: True},
            "mutants": [
                {"name": "reopen", "when": {"event": "close"}, "mode": "identity"}
            ],
            "scan_bypass": True,
            "managed_fields": ["status"],
            "allow_no_mutants": True,
        },
        cwd=tmp_path,
        read_roots=(tmp_path,),
    )
    assert any("backdoor" in loc or "status" in loc for loc in res.bypass_writes), (
        res.bypass_writes
    )


# ---------------------------------------------------------------------------
# 6. [execution_receipt] with / without formal receipt + tool registration
# ---------------------------------------------------------------------------


async def test_execution_receipt_appends_formal_line_only_when_present(
    tmp_path: Path,
) -> None:
    base = format_execution_receipt(_tel())
    assert "\nformal:" not in base
    assert base == "[execution_receipt: steps=2 | tools=state_check×1 | wiki_rev=none]"

    storage = build_ledger_store(tmp_path / "receipt.db")
    try:
        settled = TaskRecord(
            task_id="task_formal_demo",
            session_id="sess_formal_demo",
            parent_task_id=None,
            origin_event_id="ev_1",
            origin_call_id=None,
            thread_key="web:formal",
            kind=TaskKind.DISPATCH,
            specialist="coder",
            depth=0,
            status=TaskStatus.DONE,
            report_status=None,
            prompt="check watch fsm",
            reply_target=None,
            summary="verified",
            final_message_id=None,
            created_at="2026-12-17T00:00:00Z",
            updated_at="2026-12-17T00:00:00Z",
        )

        without = await format_child_report_with_receipt(
            storage.store, "coder", settled, receipt_dirs=(tmp_path,)
        )
        assert "\nformal:" not in without.content

        res = run_state_check(
            {
                "task_id": settled.task_id,
                "lang": "python",
                "module": "src/nika/storage/watch_fsm.py",
                "step_fn": "step_watch",
                "state_of": lambda tr: tr.snap,
                "initials": [WatchSnapshot(state="sleeping", schedule_kind="once")],
                "events": ["claim_wake", "settle_done", "timer_tick"],
                "key_of": lambda s: (s.state, s.lease, s.has_woken),
                "invariants": {
                    "INV_terminal": lambda s: s.state != "done" or s.lease == "none"
                },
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
            out_dir=tmp_path,
        )
        # A receipt file on disk alone (no tool call in this turn) is NOT trusted.
        still_without = await format_child_report_with_receipt(
            storage.store, "coder", settled, receipt_dirs=(tmp_path,)
        )
        assert "\nformal:" not in still_without.content

        from nextloop import EventType, NewEvent, SurfaceOp

        epoch, seq, _ = await storage.store.attach_writer(
            settled.session_id, force=True
        )
        await storage.store.append(
            settled.session_id,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.TOOL_CALL,
                    1,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": "sc_demo",
                        "name": "state_check",
                        "arguments": "{}",
                    },
                ),
                NewEvent(
                    EventType.TOOL_RESULT,
                    1,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": "sc_demo",
                        "outcome": {
                            "kind": "completed",
                            "is_error": False,
                            "content": json.dumps(
                                {
                                    "task_id": settled.task_id,
                                    "ok": res.ok,
                                    "receipt_path": res.receipt_path,
                                }
                            ),
                        },
                    },
                ),
            ],
        )
        with_formal = await format_child_report_with_receipt(
            storage.store, "coder", settled, receipt_dirs=(tmp_path,)
        )
        lines = with_formal.content.splitlines()
        assert any(ln.startswith("[execution_receipt:") for ln in lines)
        formal_lines = [ln for ln in lines if ln.startswith("formal: ")]
        assert len(formal_lines) == 1
        assert "1/1 inv | 1/1 mutants killed" in formal_lines[0]
    finally:
        storage.store.close()


async def test_state_check_tool_entry_and_path_containment(tmp_path: Path) -> None:
    assert "state_check" in ALL_DECLARED_TOOLS
    assert STATE_CHECK_SPEC.name == "state_check"
    runtime = NikaToolRuntime()
    receipts_dir = tmp_path / "server_receipts"
    register_state_check_tool(
        runtime,
        WorkspaceMount(roots=(REPO_ROOT,), scratch_roots=(tmp_path,)),
        receipts_dir=receipts_dir,
    )
    ident = SessionIdentity(
        session_id="sess_sc",
        task_id="task_sc_tool",
        specialist=SpecialistId.CODER,
        kind=TaskKind.DISPATCH,
        depth=1,
    )
    scoped = runtime.scope(ident, frozenset({"state_check"}))
    spec_payload = {
        "lang": "python",
        "module": "src/nika/storage/watch_fsm.py",
        "step_fn": "step_watch",
        "state_of": "tests.test_formal_explorer:_watch_snap",
        "initials": [{"state": "sleeping", "schedule_kind": "once"}],
        "initial_factory": "tests.test_formal_explorer:_watch_initials",
        "events": ["claim_wake", "settle_done"],
        "key_of": "tests.test_formal_explorer:_watch_key",
        "invariants": {
            "INV_terminal": "tests.test_formal_explorer:_watch_terminal_inv"
        },
        "mutants": [
            {
                "name": "lease_leak",
                "when": {"state": "done"},
                "set_fields": {"lease": "running"},
            }
        ],
    }
    async def _call(payload: dict[str, Any], cid: str) -> Completed:
        res = await scoped.execute(
            ToolCall(cid, "state_check", json.dumps(payload)),
            payload,
            session_id="sess_sc",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(res, Completed)
        return res

    out = await _call(spec_payload, "tc_sc_1")
    assert out.is_error is False, out
    body = json.loads(str(out.content))
    assert body["ok"] is True
    assert body["mutants_killed"] == ["lease_leak"]
    assert (receipts_dir / "formal_receipts" / "task_sc_tool.json").is_file()

    # Escapes / traversal must be rejected before importing or writing anything.
    escaped_module = await _call(
        {"lang": "python", "module": "/etc/passwd", "step_fn": "x"},
        "tc_sc_2",
    )
    assert escaped_module.is_error is True
    assert "outside allowed roots" in str(escaped_module.content)

    bad_task = await _call({**spec_payload, "task_id": "../escape"}, "tc_sc_3")
    assert bad_task.is_error is True
    assert "cross-task receipt override denied" in str(bad_task.content)

    escaped_out = await _call({**spec_payload, "out_dir": "/etc"}, "tc_sc_4")
    assert escaped_out.is_error is True
    assert "server-controlled receipts directory" in str(escaped_out.content)


def _watch_snap(tr: Any) -> Any:
    return tr.snap


def _watch_initials(raw: list[dict[str, Any]]) -> list[WatchSnapshot]:
    return [WatchSnapshot(**item) for item in raw]


def _watch_key(s: WatchSnapshot) -> tuple[str, str, bool]:
    return (s.state, s.lease, s.has_woken)


def _watch_terminal_inv(s: WatchSnapshot) -> bool:
    return s.state != "done" or s.lease == "none"


def test_specialist_packs_grant_state_check_to_coder_top_talent_eval() -> None:
    from nika.skills.packs import load_specialist_packs

    packs = load_specialist_packs(
        REPO_ROOT / "specialists", available_tools=list(ALL_DECLARED_TOOLS)
    )
    for role in ("coder", "top_talent", "eval"):
        assert "state_check" in packs[role].tools, role
    assert "state_check" not in packs["main"].tools


async def test_execution_receipt_falls_back_to_state_check_tool_result(
    tmp_path: Path,
) -> None:
    from nextloop import EventType, NewEvent, SurfaceOp

    result = run_state_check(
        {
            "task_id": "task_trace_fallback",
            "lang": "python",
            "module": "src/nika/storage/watch_fsm.py",
            "step_fn": "step_watch",
            "state_of": lambda tr: tr.snap,
            "initials": [WatchSnapshot(state="sleeping", schedule_kind="once")],
            "events": ["claim_wake", "settle_done"],
            "key_of": lambda s: (s.state, s.lease, s.has_woken),
            "invariants": {"INV_terminal": _watch_terminal_inv},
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
        out_dir=tmp_path,
    )
    storage = build_ledger_store(tmp_path / "trace.db")
    try:
        sid = "sess_trace_fallback"
        epoch, seq, _ = await storage.store.attach_writer(sid, force=True)
        await storage.store.append(
            sid,
            epoch,
            seq + 1,
            [
                NewEvent(
                    EventType.TOOL_CALL,
                    1,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": "sc_1",
                        "name": "state_check",
                        "arguments": "{}",
                    },
                ),
                NewEvent(
                    EventType.TOOL_RESULT,
                    1,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={
                        "call_id": "sc_1",
                        "outcome": {
                            "kind": "completed",
                            "is_error": False,
                            "content": json.dumps(
                                {
                                    "task_id": "task_trace_fallback",
                                    "ok": result.ok,
                                    "receipt_path": result.receipt_path,
                                }
                            ),
                        },
                    },
                ),
            ],
        )
        settled = TaskRecord(
            task_id="task_trace_fallback",
            session_id=sid,
            parent_task_id=None,
            origin_event_id="ev_1",
            origin_call_id=None,
            thread_key="web:formal",
            kind=TaskKind.DISPATCH,
            specialist="coder",
            depth=0,
            status=TaskStatus.DONE,
            report_status=None,
            prompt="check watch fsm",
            reply_target=None,
            summary="verified",
            final_message_id=None,
            created_at="2026-12-17T00:00:00Z",
            updated_at="2026-12-17T00:00:00Z",
        )
        untrusted_dir = await format_child_report_with_receipt(
            storage.store, "coder", settled
        )
        assert "untrusted receipt path | FAIL" in untrusted_dir.content
        report = await format_child_report_with_receipt(
            storage.store, "coder", settled, receipt_dirs=(tmp_path,)
        )
        assert "formal: " in report.content
        assert "1/1 inv | 1/1 mutants killed" in report.content
    finally:
        storage.store.close()


async def test_arm_b_bench_adapter_mounts_real_state_check(tmp_path: Path) -> None:
    from nextloop import ToolRegistry

    from nika.formal.bench_adapter import register_bench_tools

    reg = ToolRegistry()
    trace: list[str] = []
    ledger: dict[str, Any] = {}
    register_bench_tools(
        reg,
        tmp_path,
        trace,
        arm_cfg={"extra_tools": ["state_check"]},
        ledger=ledger,
    )
    assert "state_check" in {s.name for s in reg.catalog()}
    (tmp_path / "toy_fsm.py").write_text(
        "def step(s, ev):\n    return {'on': True} if ev == 'go' else s\n"
        "def inv(s, ev, ns):\n    return ns['on'] if ev == 'go' else True\n",
        encoding="utf-8",
    )
    payload = {
        "lang": "python",
        "module": "toy_fsm.py",
        "step_fn": "step",
        "initials": [{"on": False}],
        "events": ["go"],
        "invariants": {"INV": "toy_fsm.py:inv"},
        "mutants": [
            {"name": "stuck", "when": {"event": "go"}, "mode": "identity"}
        ],
    }
    out = await reg.execute(
        ToolCall("b1", "state_check", json.dumps(payload)),
        payload,
        session_id="s_b",
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )
    assert isinstance(out, Completed)
    assert out.is_error is False, out
    assert json.loads(str(out.content))["ok"] is True
    assert ledger["state_checks"][-1]["states"] == 2
    assert ledger["state_checks"][-1]["mutants_killed"] == "1/1"

    # Sandbox read_roots must NOT include the outer experimental repository.
    escaped = await reg.execute(
        ToolCall(
            "b2",
            "state_check",
            json.dumps({"lang": "python", "module": str(REPO_ROOT / "src/nika/storage/watch_fsm.py")}),
        ),
        {"lang": "python", "module": str(REPO_ROOT / "src/nika/storage/watch_fsm.py")},
        session_id="s_b",
        turn=1,
        step=2,
        cancel=asyncio.Event(),
    )
    assert isinstance(escaped, Completed)
    assert escaped.is_error is True
