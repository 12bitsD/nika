"""Sandbox benchmark adapter: mount the real Arm B / Arm C tools into runner.py.

Contract (`formal-bench/bench_formal_adapter.py`):
    register_bench_tools(reg, ws, trace, *, arm_cfg: dict, ledger: dict)

- Uses the same `ProveGateKeeper` / `run_state_check` / `run_spec_card` /
  `run_prove_audit` implementations as production (including Frame/Close beats).
- Populates `ledger["state_checks"]` and `ledger["spec_card"]["non_goals"]` in the
  exact shape `formal-bench/runner.py` reads.
- Accepts both declarative explorer specs and the reference adapter's
  `entry=` script / `risk_tier` / `verdict_summary` calling conventions.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

if TYPE_CHECKING:
    from nika.formal.gates import ProveGateKeeper

_STATES_RE = re.compile(r"states[=:\s]+(\d+)")
_MUTANTS_RE = re.compile(r"mutants_killed[=:\s]+(\d+)\s*/\s*(\d+)")

BENCH_STATE_CHECK_COMPAT_SPEC = ToolSpec(
    name="state_check",
    description="Run a workspace BFS/invariant+mutation script (python|node) and return a structured formal receipt",
    parameters={
        "type": "object",
        "properties": {
            "lang": {"type": "string", "enum": ["python", "node"]},
            "entry": {"type": "string"},
            "module": {"type": "string"},
            "step_fn": {"type": "string"},
            "initials": {"type": "array", "items": {}},
            "events": {"type": "array", "items": {}},
            "invariants": {"type": "object"},
            "mutants": {"type": "array", "items": {"type": "object"}},
        },
        "additionalProperties": True,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)

BENCH_SPEC_CARD_COMPAT_SPEC = ToolSpec(
    name="spec_card",
    description="Lock scope, information layers, invariants and optimality metric before coding",
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["init", "audit"]},
            "risk_tier": {
                "type": "string",
                "enum": ["high", "medium", "low", "non_code"],
            },
            "tier": {"type": "string", "enum": ["high", "medium", "low"]},
            "scope": {"type": ["object", "string"]},
            "non_goals": {"type": "string"},
            "information_layers": {"type": ["array", "string"]},
            "invariants": {"type": "array", "items": {}},
            "optimality_metric": {"type": "string"},
            "optimality_contract": {"type": "object"},
        },
        "additionalProperties": True,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)

BENCH_PROVE_AUDIT_COMPAT_SPEC = ToolSpec(
    name="prove_audit",
    description="Run final stop-gate audit (spec card, assert-backed probes, sound claims) before reporting",
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string"},
            "verdict_summary": {"type": "string"},
            "evidence_level": {"type": "string"},
            "unmodeled": {"type": "string"},
            "contract_change_reason": {"type": "string"},
            "reason": {"type": "string"},
            "metrics": {"type": "object"},
        },
        "additionalProperties": True,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)


def _ensure_local_nika_path() -> None:
    """Let standalone runner imports resolve `nika.formal.*` to this worktree."""
    src_dir = Path(__file__).resolve().parents[2]
    pkg_dir = Path(__file__).resolve().parents[1]
    if str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))
    base_nika = sys.modules.get("nika")
    if base_nika is not None and hasattr(base_nika, "__path__"):
        if str(pkg_dir) not in [str(p) for p in base_nika.__path__]:
            base_nika.__path__.insert(0, str(pkg_dir))
    formal_pkg = sys.modules.get("nika.formal")
    if formal_pkg is not None and hasattr(formal_pkg, "__path__"):
        if str(pkg_dir) not in [str(p) for p in formal_pkg.__path__]:
            formal_pkg.__path__.insert(0, str(pkg_dir))


def _completed(payload: Mapping[str, Any]) -> Completed:
    return Completed(json.dumps(dict(payload), ensure_ascii=False))


def _run_entry_script(
    root: Path, lang: str, entry: str, trace: list[str], timeout: float = 45.0
) -> dict[str, Any]:
    target = (root / entry).resolve()
    if root not in target.parents or not target.is_file():
        raise ValueError(f"entry not in workspace: {entry}")
    argv = (
        [sys.executable, str(target)]
        if lang == "python"
        else ["node", str(target)]
    )
    t0 = time.monotonic()
    proc = subprocess.Popen(
        argv,
        cwd=str(root),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        return {
            "entry": entry,
            "exit_code": 124,
            "states": None,
            "mutants_killed": "0/0",
            "duration_ms": round((time.monotonic() - t0) * 1000, 1),
            "tail": f"TIMEOUT after {timeout}s",
        }
    out = stdout + stderr
    sm = _STATES_RE.search(out)
    mm = _MUTANTS_RE.search(out)
    killed_str = f"{mm.group(1)}/{mm.group(2)}" if mm else "0/0"
    trace.append(
        f"state_check({entry}) -> rc={proc.returncode} states={sm.group(1) if sm else None}"
    )
    return {
        "entry": entry,
        "exit_code": proc.returncode,
        "states": int(sm.group(1)) if sm else None,
        "mutants_killed": killed_str,
        "duration_ms": round((time.monotonic() - t0) * 1000, 1),
        "tail": out[-600:],
    }


def register_bench_tools(
    reg: Any,
    ws: Path,
    trace: list[str],
    *,
    arm_cfg: Mapping[str, Any],
    ledger: dict[str, Any],
) -> None:
    """Mount real `spec_card` / `state_check` / `prove_audit` into a sandbox registry."""
    _ensure_local_nika_path()
    from nika.formal.explorer import run_state_check
    from nika.formal.gates import (
        ProveGateKeeper,
        run_prove_audit,
    )
    from nika.formal.spec_card import run_spec_card

    root = Path(ws).resolve()
    extra = {str(x) for x in arm_cfg.get("extra_tools") or ()}
    hard_gates = bool((arm_cfg.get("hard_gates") or {}).get("enabled"))
    prove_tasks: set[str] = {"bench_task"}
    keeper = ProveGateKeeper(root, prove_tasks=prove_tasks)
    keeper.bind_author("bench_task", "s_bench_author", role="coder")
    ledger["repo_root"] = str(root)
    ledger["implementation"] = "nika.formal.bench_adapter"

    def _record(name: str, args: Mapping[str, Any], result: Any = None) -> None:
        trace.append(f"{name}:{sorted(args.keys())}")
        calls = ledger.setdefault("calls", [])
        if isinstance(calls, list):
            entry: dict[str, Any] = {"tool": name, "args": dict(args)}
            if result is not None:
                entry["result"] = result
            calls.append(entry)

    if "spec_card" in extra:

        def _spec_card(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
            del ctx
            payload = {**args, "task_id": "bench_task"}
            out = run_spec_card(payload, root=root, default_task_id="bench_task")
            ledger["spec_card"] = out
            _record("spec_card", args, out)
            return Completed(
                f"SPEC_CARD_LOCKED tier={out.get('tier')} invariants={len(out.get('invariants') or ())}\n"
                + json.dumps(out, ensure_ascii=False)
            )

        reg.register(BENCH_SPEC_CARD_COMPAT_SPEC, _spec_card)

    if "state_check" in extra:

        def _state_check(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
            del ctx
            payload = dict(args)
            payload.pop("out_dir", None)
            if payload.get("entry") and not payload.get("module"):
                rec = _run_entry_script(
                    root,
                    str(payload.get("lang") or "python"),
                    str(payload["entry"]),
                    trace,
                )
                ledger.setdefault("state_checks", []).append(rec)
                _record("state_check", args, rec)
                return _completed(rec)
            task_id = str(payload.get("task_id") or "bench_task")
            payload["task_id"] = task_id
            res = run_state_check(
                payload,
                cwd=root,
                read_roots=(root,),
                out_dir=root / ".nika",
            )
            killed = len(res.mutants_killed)
            total = killed + len(res.mutants_survived)
            summary = {
                "ok": res.ok,
                "target": res.target,
                "reachable_states": res.reachable_states,
                "transitions": res.transitions,
                "truncated": res.truncated,
                "invariants": res.invariants,
                "mutants_killed": list(res.mutants_killed),
                "mutants_survived": list(res.mutants_survived),
                "vacuous_proof": res.vacuous_proof,
                "shortest_counterexample": (
                    res.shortest_counterexample.to_dict()
                    if res.shortest_counterexample
                    else None
                ),
                "unmodeled_entrypoints": list(res.unmodeled_entrypoints),
                "bypass_writes": list(res.bypass_writes),
                "elapsed_ms": res.elapsed_ms,
                "receipt_path": res.receipt_path,
            }
            ledger.setdefault("state_checks", []).append(
                {
                    "entry": res.target,
                    "exit_code": 0 if res.ok else 1,
                    "states": res.reachable_states,
                    "mutants_killed": f"{killed}/{total}",
                    "duration_ms": res.elapsed_ms,
                    "receipt": res.to_receipt(task_id).to_dict(),
                }
            )
            _record("state_check", args, summary)
            return _completed(summary)

        reg.register(BENCH_STATE_CHECK_COMPAT_SPEC, _state_check)

    if "prove_audit" in extra:

        def _prove_audit(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
            del ctx
            payload = dict(args)
            if payload.get("metrics"):
                keeper.record_measurements("bench_task", payload["metrics"])
            out = run_prove_audit(
                payload,
                root=root,
                default_task_id="bench_task",
                session_id="s_bench_author",
                role="coder",
            )
            ledger["prove_audit"] = out
            _record("prove_audit", args, out)
            if hard_gates and not out["ok"]:
                return Completed(
                    f"PROVE_AUDIT_BLOCKED: {out['decision']} problems={out.get('problems')}\n"
                    + json.dumps(out, ensure_ascii=False)
                )
            return Completed("PROVE_AUDIT_OK " + json.dumps(out, ensure_ascii=False))

        reg.register(BENCH_PROVE_AUDIT_COMPAT_SPEC, _prove_audit)

    if hard_gates:
        handlers = getattr(reg, "_handlers", None)
        if isinstance(handlers, dict):
            for tool_name in ("write", "edit", "report_task"):
                orig = handlers.get(tool_name)
                if orig is None:
                    continue
                handlers[tool_name] = _wrap_guarded_handler(
                    tool_name, orig, keeper, ledger, _record
                )


def _wrap_guarded_handler(
    tool_name: str,
    orig: Callable[..., Any],
    keeper: ProveGateKeeper,
    ledger: dict[str, Any],
    record: Callable[..., None],
) -> Callable[..., Any]:
    """Reuse the exact production `ProveGateKeeper.pre_tool_gate` hook logic."""
    is_async = inspect.iscoroutinefunction(orig)

    def _precheck(args: Mapping[str, Any]) -> tuple[str, str]:
        blocked = keeper.pre_tool_gate(
            tool_name, args, "bench_task", session_id="s_bench_author"
        )
        if blocked:
            events = ledger.setdefault("blocked_events", [])
            if isinstance(events, list):
                events.append(blocked)
            return blocked, ""
        advisory = ""
        if tool_name in {"write", "edit"}:
            target = (keeper.root / str(args.get("path") or "")).resolve()
            text = (
                target.read_text(encoding="utf-8", errors="replace")
                if target.is_file()
                else ""
            )
            advisory = keeper.track_edit(
                "bench_task", target, content=text, action=tool_name
            )
        return "", advisory

    def _append_advisory(outcome: Any, advisory: str) -> Any:
        if advisory and isinstance(outcome, Completed):
            return Completed(f"{outcome.content}\n\n{advisory}")
        return outcome

    if is_async:

        async def _async_wrapped(
            args: Mapping[str, Any], ctx: ToolContext
        ) -> Any:
            blocked, advisory = _precheck(args)
            if blocked:
                record(f"gate:{tool_name}", args, {"blocked": blocked})
                return Completed(blocked, is_error=True)
            return _append_advisory(await orig(args, ctx), advisory)

        return _async_wrapped

    def _sync_wrapped(args: Mapping[str, Any], ctx: ToolContext) -> Any:
        blocked, advisory = _precheck(args)
        if blocked:
            record(f"gate:{tool_name}", args, {"blocked": blocked})
            return Completed(blocked, is_error=True)
        return _append_advisory(orig(args, ctx), advisory)

    return _sync_wrapped
