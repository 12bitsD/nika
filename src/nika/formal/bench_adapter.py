"""Sandbox benchmark adapter for Arm B: mount real `state_check` into runner.py.

Contract (`formal-bench/bench_formal_adapter.py`):
    register_bench_tools(reg, ws, trace, *, arm_cfg: dict, ledger: dict)
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from nextloop import Completed, ToolContext

_REPO_ROOT = Path(__file__).resolve().parents[3]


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
    from nika.formal.tool import STATE_CHECK_SPEC

    root = Path(ws).resolve()
    ledger["repo_root"] = str(root)
    ledger["implementation"] = "nika.formal.bench_adapter"

    def _state_check(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        del ctx
        payload = dict(args)
        task_id = str(payload.get("task_id") or "bench_task")
        payload["task_id"] = task_id
        payload.pop("out_dir", None)
        trace.append(f"state_check:{sorted(args.keys())}")
        res = run_state_check(
            payload,
            cwd=root,
            read_roots=(root, _REPO_ROOT),
            out_dir=root / ".nika",
        )
        receipts = ledger.setdefault("receipts", {})
        if isinstance(receipts, dict):
            receipts[task_id] = res.to_receipt(task_id).to_dict()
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
        ledger.setdefault("calls", []).append({"tool": "state_check", "result": summary})
        return Completed(json.dumps(summary, ensure_ascii=False))

    reg.register(STATE_CHECK_SPEC, _state_check)
