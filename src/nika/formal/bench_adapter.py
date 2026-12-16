"""Sandbox benchmark adapter: mount the real Arm B / Arm C tools into runner.py.

Contract (`formal-bench/bench_formal_adapter.py`):
    register_bench_tools(reg, ws, trace, *, arm_cfg: dict, ledger: dict)
"""

from __future__ import annotations

import inspect
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nextloop import Completed, ToolContext

if TYPE_CHECKING:
    from nika.formal.gates import ProveGateKeeper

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


def _completed(payload: Mapping[str, Any]) -> Completed:
    return Completed(json.dumps(dict(payload), ensure_ascii=False))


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
        PROVE_AUDIT_SPEC,
        ProveGateKeeper,
        run_prove_audit,
    )
    from nika.formal.spec_card import SPEC_CARD_SPEC, run_spec_card
    from nika.formal.tool import STATE_CHECK_SPEC

    root = Path(ws).resolve()
    extra = {str(x) for x in arm_cfg.get("extra_tools") or ()}
    hard_gates = bool((arm_cfg.get("hard_gates") or {}).get("enabled"))
    keeper = ProveGateKeeper(root)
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
            out = run_spec_card(args, root=root, default_task_id="bench_task")
            ledger["spec_card"] = out
            _record("spec_card", args, out)
            return _completed(out)

        reg.register(SPEC_CARD_SPEC, _spec_card)

    if "state_check" in extra:

        def _state_check(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
            del ctx
            payload = dict(args)
            task_id = str(payload.get("task_id") or "bench_task")
            payload["task_id"] = task_id
            payload.pop("out_dir", None)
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
            _record("state_check", args, summary)
            return _completed(summary)

        reg.register(STATE_CHECK_SPEC, _state_check)

    if "prove_audit" in extra:

        def _prove_audit(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
            del ctx
            out = run_prove_audit(args, root=root, default_task_id="bench_task")
            ledger["prove_audit"] = out
            _record("prove_audit", args, out)
            return _completed(out)

        reg.register(PROVE_AUDIT_SPEC, _prove_audit)

    if hard_gates:
        handlers = getattr(reg, "_handlers", None)
        if isinstance(handlers, dict):
            for tool_name in ("write", "edit"):
                orig = handlers.get(tool_name)
                if orig is None:
                    continue
                handlers[tool_name] = _wrap_mutation_handler(
                    tool_name, orig, keeper, ledger, _record
                )


def _wrap_mutation_handler(
    tool_name: str,
    orig: Any,
    keeper: ProveGateKeeper,
    ledger: dict[str, Any],
    record: Any,
) -> Any:
    is_async = inspect.iscoroutinefunction(orig)

    def _precheck(args: Mapping[str, Any]) -> str:
        raw_path = str(args.get("path") or "")
        target = (keeper.root / raw_path).resolve()
        before = (
            target.read_text(encoding="utf-8", errors="replace")
            if target.is_file()
            else None
        )
        after: str | None = None
        if tool_name == "write":
            after = str(args.get("content") or "")
        elif before is not None:
            old = str(args.get("old_text") or "")
            if old and old in before:
                after = before.replace(old, str(args.get("new_text") or ""), 1)
        reason = str(args.get("contract_change_reason") or "")
        msg = keeper.check_spec_contract(
            "bench_task", target, content=after, before=before, reason=reason
        )
        if not msg:
            msg = keeper.track_edit(
                "bench_task",
                target,
                content=after,
                before=before,
                action=tool_name,
            )
        if msg:
            events = ledger.setdefault("blocked_events", [])
            if isinstance(events, list):
                events.append(msg)
        return msg

    if is_async:

        async def _async_wrapped(
            args: Mapping[str, Any], ctx: ToolContext
        ) -> Any:
            blocked = _precheck(args)
            if blocked:
                record(f"gate:{tool_name}", args, {"blocked": blocked})
                return Completed(blocked, is_error=True)
            return await orig(args, ctx)

        return _async_wrapped

    def _sync_wrapped(args: Mapping[str, Any], ctx: ToolContext) -> Any:
        blocked = _precheck(args)
        if blocked:
            record(f"gate:{tool_name}", args, {"blocked": blocked})
            return Completed(blocked, is_error=True)
        return orig(args, ctx)

    return _sync_wrapped
