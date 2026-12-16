"""`spec_card`: lock the verification contract upfront and statically audit it."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from nika.core.tools import NikaToolRuntime
from nika.formal.receipt import validate_task_id, write_json_atomic
from nika.workspace.workspace import WorkspaceMount, _allowed_roots_for

_TIERS = ("low", "medium", "high")
_LEVELS = ("det", "trace", "eval")
_DEFAULT_STOP_ROUNDS = {"low": 1, "medium": 2, "high": 3}
_PLACEHOLDER_REFS = frozenset({"", "...", "tbd", "todo", "none", "n/a"})
_TAUTOLOGIES = frozenset({"true", "1 == 1", "pass"})

SPEC_CARD_SPEC = ToolSpec(
    name="spec_card",
    description="初始化或静态审计形式化契约卡（范围/信息层/不变式/最优口径）",
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["init", "audit"]},
            "task_id": {
                "type": "string",
                "description": "契约卡 <task_id>.json（默认当前任务 ID）",
            },
            "tier": {
                "type": "string",
                "enum": list(_TIERS),
                "description": "风险档：low（1轮停机）/ medium（≤2轮）/ high（≤3轮）",
            },
            "scope": {"type": "object"},
            "information_layers": {"type": "array", "items": {"type": "object"}},
            "invariants": {"type": "array", "items": {"type": "object"}},
            "optimality_contract": {"type": "object"},
        },
        "required": ["action"],
        "additionalProperties": True,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)


def spec_card_path(task_id: str, root: Path) -> Path:
    return root / ".nika" / "specs" / f"{validate_task_id(task_id)}.json"


def load_spec_card(task_id: str, root: Path) -> dict[str, Any] | None:
    path = spec_card_path(task_id, root)
    if not path.is_file():
        return None
    raw = json.loads(path.read_text(encoding="utf-8"))
    return dict(raw) if isinstance(raw, Mapping) else None


def init_spec_card(
    args: Mapping[str, Any], *, root: Path, default_task_id: str = ""
) -> dict[str, Any]:
    task_id = validate_task_id(str(args.get("task_id") or default_task_id))
    tier = str(args.get("tier") or "medium").strip().lower()
    if tier not in _TIERS:
        raise ValueError(f"spec_card tier must be one of {_TIERS}")
    scope_raw = args.get("scope") or {}
    if not isinstance(scope_raw, Mapping):
        raise ValueError("spec_card scope must be an object")
    scope = {
        "entrypoints": [str(x) for x in scope_raw.get("entrypoints") or ()],
        "unmodeled": [str(x) for x in scope_raw.get("unmodeled") or ()],
        "assumptions": [str(x) for x in scope_raw.get("assumptions") or ()],
        "state_machine": str(scope_raw.get("state_machine") or ""),
    }
    if tier != "low" and not scope["entrypoints"]:
        raise ValueError("medium/high spec_card requires scope.entrypoints")
    layers = [dict(x) for x in args.get("information_layers") or ()]
    invariants = [dict(x) for x in args.get("invariants") or ()]
    if tier != "low" and not invariants:
        raise ValueError("medium/high spec_card requires >=1 invariant")
    opt_raw = args.get("optimality_contract") or {}
    if not isinstance(opt_raw, Mapping):
        raise ValueError("optimality_contract must be an object")
    level = str(opt_raw.get("level") or "trace").strip().lower()
    if level not in _LEVELS:
        raise ValueError(f"optimality_contract.level must be one of {_LEVELS}")
    metrics = [str(m) for m in opt_raw.get("metrics") or ("loc",)]
    budget = str(opt_raw.get("budget") or "no regression vs baseline").strip()
    cap = _DEFAULT_STOP_ROUNDS[tier]
    stop_rounds = min(
        max(1, int(opt_raw.get("stop_rounds") or cap)), cap
    )
    card = {
        "task_id": task_id,
        "tier": tier,
        "verification_budget": (
            "lightweight" if tier == "low" else "standard" if tier == "medium" else "deep"
        ),
        "scope": scope,
        "information_layers": layers,
        "invariants": invariants,
        "optimality_contract": {
            "level": level,
            "metrics": metrics,
            "budget": budget,
            "stop_rounds": stop_rounds,
        },
        "metrics_locked": True,
        "created_at": datetime.now(UTC).isoformat(),
    }
    from nika.formal.gates import ProveGateKeeper

    dest = spec_card_path(task_id, root)
    write_json_atomic(dest, card)
    ProveGateKeeper(root).record_spec(task_id, card)
    return {
        "ok": True,
        "task_id": task_id,
        "tier": tier,
        "verification_budget": card["verification_budget"],
        "stop_rounds": stop_rounds,
        "metrics_locked": True,
        "spec_path": str(dest),
    }


def audit_spec_card(task_id: str, *, root: Path) -> dict[str, Any]:
    card = load_spec_card(task_id, root)
    if card is None:
        return {
            "ok": False,
            "task_id": task_id,
            "findings": [
                {
                    "code": "MISSING_SPEC_CARD",
                    "detail": f"spec_card not initialized for task {task_id}",
                }
            ],
            "invariants_status": {},
        }
    findings: list[dict[str, str]] = []
    inv_status: dict[str, str] = {}
    for idx, inv in enumerate(card.get("invariants") or ()):
        inv_id = str(inv.get("id") or f"INV-{idx + 1}")
        ref = str(inv.get("check_ref") or "").strip()
        expr = str(inv.get("expr") or "").strip()
        if ref.lower() in _PLACEHOLDER_REFS:
            findings.append(
                {
                    "code": "UNVERIFIED_PROSE",
                    "invariant": inv_id,
                    "detail": "invariant has no executable check_ref",
                }
            )
            inv_status[inv_id] = "UNVERIFIED_PROSE"
        elif expr.lower() in _TAUTOLOGIES:
            findings.append(
                {
                    "code": "TAUTOLOGICAL_EXPR",
                    "invariant": inv_id,
                    "detail": f"tautological invariant expr: {expr!r}",
                }
            )
            inv_status[inv_id] = "TAUTOLOGICAL_EXPR"
        else:
            inv_status[inv_id] = "BOUND"
    opt = card.get("optimality_contract") or {}
    scope = card.get("scope") or {}
    if opt.get("level") == "det":
        has_model = bool(scope.get("state_machine")) or any(
            (root / ".nika" / "formal_receipts" / f"{task_id}.json").is_file()
            for _ in (0,)
        )
        if not has_model:
            findings.append(
                {
                    "code": "UNSOUND_CLAIM",
                    "detail": (
                        "optimality_contract.level='det' requires a finite "
                        "state_machine target or state_check receipt"
                    ),
                }
            )
    if not card.get("metrics_locked") or not opt.get("metrics"):
        findings.append(
            {"code": "UNLOCKED_METRICS", "detail": "metrics were not locked upfront"}
        )
    return {
        "ok": not findings,
        "task_id": task_id,
        "tier": card.get("tier"),
        "findings": findings,
        "invariants_status": inv_status,
    }


def run_spec_card(
    args: Mapping[str, Any], *, root: Path, default_task_id: str = ""
) -> dict[str, Any]:
    action = str(args.get("action") or "").strip()
    task_id = validate_task_id(str(args.get("task_id") or default_task_id))
    if action == "init":
        return init_spec_card(args, root=root, default_task_id=task_id)
    if action == "audit":
        return audit_spec_card(task_id, root=root)
    raise ValueError(f"unsupported spec_card action: {action!r}")


def register_spec_card_tool(runtime: NikaToolRuntime, mount: WorkspaceMount) -> None:
    def _handle(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        roots = _allowed_roots_for(runtime, ctx.session_id, mount)
        if not roots:
            raise PermissionError("No permitted roots for spec_card")
        ident = runtime.get_identity(ctx.session_id)
        task_id = ident.task_id if ident is not None else ""
        result = run_spec_card(args, root=roots[0], default_task_id=task_id)
        return Completed(json.dumps(result, ensure_ascii=False))

    runtime.register(
        SPEC_CARD_SPEC,
        _handle,
        roles=["main", "coder", "top_talent", "eval"],
    )
