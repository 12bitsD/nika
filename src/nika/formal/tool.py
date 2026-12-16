"""`state_check` tool registration with workspace containment.

Read-only over production modules (resolved inside the caller's allowed read
roots); writes only the machine receipt JSON under `<out_dir>/formal_receipts/`.
Never invokes a shell and never mutates production files or database tables.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping, Sequence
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
from nika.formal.explorer import run_state_check
from nika.formal.receipt import resolve_receipts_dir, validate_task_id
from nika.workspace.workspace import (
    WorkspaceMount,
    _allowed_roots_for,
    resolve_read_path,
)

STATE_CHECK_SPEC = ToolSpec(
    name="state_check",
    description=(
        "对生产 Python/Node 状态机做全状态 BFS、不变式校验、最短反例与强制变异自检"
    ),
    parameters={
        "type": "object",
        "properties": {
            "lang": {"type": "string", "enum": ["python", "node"]},
            "module": {"type": "string"},
            "step_fn": {
                "type": "string",
                "description": "转移函数名（默认 step）",
            },
            "initial_fn": {"type": "string"},
            "initials": {"type": "array", "items": {"type": "object"}},
            "events": {"type": "array", "items": {}},
            "invariants": {
                "type": "object",
                "description": "名称 -> Python 'mod:fn' 或 JS 谓词表达式",
            },
            "mutants": {
                "type": "array",
                "items": {"type": "object"},
                "description": "变异体列表；任一体存活即判 FAIL（防恒真假证）",
            },
            "max_states": {
                "type": "integer",
                "minimum": 1,
                "maximum": 200000,
                "description": "状态数上限（默认 50000，超限截断判 FAIL）",
            },
            "out_dir": {
                "type": "string",
                "description": "回执输出根目录（默认工作区 .nika/）",
            },
            "task_id": {
                "type": "string",
                "description": "回执 <task_id>.json（默认当前任务 ID）",
            },
            "spec_path": {"type": "string"},
        },
        "additionalProperties": True,
    },
    mode=ToolExecutionMode.PARALLEL,
    effect=ToolEffect.NON_IDEMPOTENT,
)


def default_receipts_dir() -> Path:
    """Server-controlled receipt directory (outside agent workspaces/CWD)."""
    return resolve_receipts_dir(Path.home() / ".nika")


def run_state_check_tool(
    args: Mapping[str, Any],
    *,
    read_roots: Sequence[Path],
    default_task_id: str = "",
    receipts_dir: Path | None = None,
) -> dict[str, Any]:
    """Execute one contained `state_check` tool call."""
    task_id = validate_task_id(default_task_id)
    payload = dict(args)
    if payload.get("spec_path"):
        spec_file = resolve_read_path(str(payload["spec_path"]), read_roots)
        loaded = json.loads(spec_file.read_text(encoding="utf-8"))
        if not isinstance(loaded, Mapping):
            raise ValueError("state_check spec_path must contain a JSON object")
        payload = {**loaded, **{k: v for k, v in payload.items() if k != "spec_path"}}
    requested_tid = str(payload.get("task_id") or "").strip()
    if requested_tid and requested_tid != task_id:
        raise PermissionError(
            "state_check task_id must match the current task; cross-task receipt override denied"
        )
    if payload.get("out_dir"):
        raise PermissionError(
            "state_check receipts are written to the server-controlled receipts directory"
        )
    payload.pop("out_dir", None)
    payload["task_id"] = task_id
    roots = tuple(r.resolve() for r in read_roots)
    if not roots:
        raise PermissionError("No permitted read roots for state_check")
    out_dir = resolve_receipts_dir(receipts_dir or default_receipts_dir())
    if out_dir.is_symlink():
        raise PermissionError(f"Symlink receipt directory denied: {out_dir}")
    result = run_state_check(
        payload,
        cwd=roots[0],
        read_roots=roots,
        out_dir=out_dir,
    )
    return {
        "task_id": task_id,
        "ok": result.ok,
        "target": result.target,
        "reachable_states": result.reachable_states,
        "transitions": result.transitions,
        "truncated": result.truncated,
        "invariants": result.invariants,
        "mutants_killed": list(result.mutants_killed),
        "mutants_survived": list(result.mutants_survived),
        "vacuous_proof": result.vacuous_proof,
        "shortest_counterexample": (
            result.shortest_counterexample.to_dict()
            if result.shortest_counterexample is not None
            else None
        ),
        "unmodeled_entrypoints": list(result.unmodeled_entrypoints),
        "bypass_writes": list(result.bypass_writes),
        "elapsed_ms": result.elapsed_ms,
        "receipt_path": result.receipt_path,
    }


def register_state_check_tool(
    runtime: NikaToolRuntime,
    mount: WorkspaceMount,
    *,
    receipts_dir: Path | None = None,
) -> None:
    """Register `state_check` with read-root containment and server-bound receipts."""
    dest = resolve_receipts_dir(receipts_dir or default_receipts_dir())

    async def _handle(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        ident = runtime.get_identity(ctx.session_id)
        task_id = ident.task_id if ident is not None else ""
        roots = _allowed_roots_for(runtime, ctx.session_id, mount)
        payload = await asyncio.to_thread(
            run_state_check_tool,
            args,
            read_roots=roots,
            default_task_id=task_id,
            receipts_dir=dest,
        )
        return Completed(json.dumps(payload, ensure_ascii=False))

    runtime.register(
        STATE_CHECK_SPEC,
        _handle,
        roles=["coder", "top_talent", "eval"],
    )
