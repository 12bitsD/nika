"""`spec_card`: lock the verification contract upfront and statically audit it."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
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


_TIER_RANK = {"low": 0, "medium": 1, "high": 2}
_HIGH_RISK_HINTS = (
    "storage/",
    "models/",
    "plan_mode.py",
    "bash_guard.py",
    "scheduler.py",
    "daemon/",
    "watch_fsm.py",
)


def compute_effective_tier(declared: str, paths: Sequence[str]) -> str:
    """Enforce a minimum risk tier from touched/declared code paths."""
    cleaned = [p.replace("\\", "/").strip() for p in paths if p and p.strip()]
    if any(any(h in p for h in _HIGH_RISK_HINTS) for p in cleaned):
        return "high"
    code_paths = [
        p
        for p in cleaned
        if p.endswith((".py", ".js", ".ts"))
        and not p.startswith(("docs/", "minutes/", "scratch/", "tests/"))
    ]
    if code_paths and _TIER_RANK.get(declared, 1) < 1:
        return "medium"
    return declared


def _normalize_invariants(raw_invs: Sequence[Any], root: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    default_refs = sorted(
        str(p.relative_to(root))
        for p in (root / "tests").glob("test_*.py")
    ) + sorted(p.name for p in root.glob("test_*.py"))
    for idx, item in enumerate(raw_invs):
        if isinstance(item, str):
            out.append(
                {
                    "id": f"INV-{idx + 1}",
                    "kind": "safety",
                    "expr": item,
                    "check_ref": default_refs[0] if default_refs else "",
                }
            )
        else:
            out.append(dict(item))
    return out


def init_spec_card(
    args: Mapping[str, Any], *, root: Path, default_task_id: str = ""
) -> dict[str, Any]:
    task_id = validate_task_id(str(args.get("task_id") or default_task_id))
    declared = str(
        args.get("tier") or args.get("risk_tier") or "medium"
    ).strip().lower()
    if declared not in _TIERS:
        raise ValueError(f"spec_card tier must be one of {_TIERS}")
    scope_raw = args.get("scope") or {}
    if isinstance(scope_raw, str):
        scope_map: Mapping[str, Any] = {
            "entrypoints": [
                str(p.relative_to(root))
                for p in sorted(root.glob("src/**/*.py"))[:8]
            ],
            "assumptions": [scope_raw] if scope_raw.strip() else [],
        }
    elif isinstance(scope_raw, Mapping):
        scope_map = scope_raw
    else:
        raise ValueError("spec_card scope must be an object or string")
    non_goals = str(args.get("non_goals") or "").strip()
    unmodeled = [str(x) for x in scope_map.get("unmodeled") or ()]
    if non_goals and non_goals not in unmodeled:
        unmodeled.append(non_goals)
    scope = {
        "entrypoints": [str(x) for x in scope_map.get("entrypoints") or ()],
        "unmodeled": unmodeled,
        "assumptions": [str(x) for x in scope_map.get("assumptions") or ()],
        "state_machine": str(scope_map.get("state_machine") or ""),
    }
    tier = compute_effective_tier(declared, scope["entrypoints"])
    layers_raw = args.get("information_layers") or ()
    layers = (
        [{"layer": layers_raw}]
        if isinstance(layers_raw, str) and layers_raw.strip()
        else [dict(x) for x in layers_raw]
        if not isinstance(layers_raw, str)
        else []
    )
    invariants = _normalize_invariants(args.get("invariants") or (), root)
    opt_raw = args.get("optimality_contract") or {}
    if not isinstance(opt_raw, Mapping):
        raise ValueError("optimality_contract must be an object")
    level = str(opt_raw.get("level") or "trace").strip().lower()
    if level not in _LEVELS:
        raise ValueError(f"optimality_contract.level must be one of {_LEVELS}")
    opt_metric = str(args.get("optimality_metric") or "").strip()
    metrics = [str(m) for m in opt_raw.get("metrics") or ((opt_metric,) if opt_metric else ("loc",))]
    budget = str(
        opt_raw.get("budget")
        or (f"{opt_metric} minimized" if opt_metric else "no regression vs baseline")
    ).strip()
    budgets = [dict(b) for b in opt_raw.get("budgets") or () if isinstance(b, Mapping)]
    cap = _DEFAULT_STOP_ROUNDS[tier]
    stop_rounds = min(
        max(1, int(opt_raw.get("stop_rounds") or cap)), cap
    )
    card = {
        "task_id": task_id,
        "declared_tier": declared,
        "tier": tier,
        "non_goals": non_goals or "; ".join(unmodeled),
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
            "budgets": budgets,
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
        **card,
        "ok": True,
        "spec_path": str(dest),
    }


def audit_spec_card(
    task_id: str, *, root: Path, touched_paths: Sequence[str] = ()
) -> dict[str, Any]:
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
    scope = card.get("scope") or {}
    paths = [*(scope.get("entrypoints") or ()), *touched_paths]
    tier = compute_effective_tier(str(card.get("tier") or "medium"), paths)
    declared = str(card.get("declared_tier") or card.get("tier") or "medium")
    if _TIER_RANK[tier] > _TIER_RANK.get(str(card.get("tier")), 1) or (
        _TIER_RANK[tier] > _TIER_RANK.get(declared, 1)
    ):
        findings.append(
            {
                "code": "TIER_TOO_LOW_FOR_SCOPE",
                "detail": f"paths require tier>={tier}, card declared {declared}",
            }
        )
    if tier != "low" and not (card.get("invariants") or ()):
        findings.append(
            {
                "code": "MISSING_INVARIANTS",
                "detail": f"tier={tier} requires >=1 invariant",
            }
        )
    if tier != "low" and not (scope.get("entrypoints") or ()):
        findings.append(
            {
                "code": "MISSING_ENTRYPOINTS",
                "detail": f"tier={tier} requires scope.entrypoints",
            }
        )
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
        "tier": tier,
        "findings": findings,
        "invariants_status": inv_status,
    }


def run_spec_card(
    args: Mapping[str, Any], *, root: Path, default_task_id: str = ""
) -> dict[str, Any]:
    action = str(args.get("action") or "init").strip()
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
