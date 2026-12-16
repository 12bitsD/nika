"""Sandbox benchmark adapter for Arm B: mount real `state_check` into runner.py.

Contract (`formal-bench/bench_formal_adapter.py`):
    register_bench_tools(reg, ws, trace, *, arm_cfg: dict, ledger: dict)

Populates `ledger["state_checks"]` in the exact shape `runner.py` reads.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

_STATES_RE = re.compile(r"states[=:\s]+(\d+)")
_MUTANTS_RE = re.compile(r"mutants_killed[=:\s]+(\d+)\s*/\s*(\d+)")

BENCH_STATE_CHECK_SPEC = ToolSpec(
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


def _run_entry_script(
    root: Path, lang: str, entry: str, timeout: float = 45.0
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
    return {
        "entry": entry,
        "exit_code": proc.returncode,
        "states": int(sm.group(1)) if sm else None,
        "mutants_killed": f"{mm.group(1)}/{mm.group(2)}" if mm else "0/0",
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
    """Mount the real Arm B `state_check` explorer into a sandbox registry."""
    del arm_cfg
    _ensure_local_nika_path()
    from nika.formal.explorer import run_state_check

    root = Path(ws).resolve()
    ledger["repo_root"] = str(root)
    ledger["implementation"] = "nika.formal.bench_adapter"

    def _state_check(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        del ctx
        payload = dict(args)
        payload.pop("out_dir", None)
        trace.append(f"state_check:{sorted(args.keys())}")
        if payload.get("entry") and not payload.get("module"):
            rec = _run_entry_script(
                root, str(payload.get("lang") or "python"), str(payload["entry"])
            )
            ledger.setdefault("state_checks", []).append(rec)
            return Completed(json.dumps(rec, ensure_ascii=False))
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
        ledger.setdefault("calls", []).append({"tool": "state_check", "result": summary})
        return Completed(json.dumps(summary, ensure_ascii=False))

    reg.register(BENCH_STATE_CHECK_SPEC, _state_check)
