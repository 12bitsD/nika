"""`prove_audit` convergence gate, `SPEC_CONTRACT_CHANGED`, `PATCH_ACCRETION_HALT`.

State lives in per-workspace `.nika/prove_ledger/<task_id>.json` (no DB changes).
Roots are resolved per session via the exact same workspace mount helper used by
`spec_card` / `prove_audit` tools, so multi-worktree `/prove` never deadlocks.
"""

from __future__ import annotations

import ast
import fnmatch
import json
import operator
import os
import re
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from nika.contracts import is_prove_prompt
from nika.core.tools import NikaToolRuntime
from nika.formal.receipt import (
    load_receipt,
    receipt_path_for,
    validate_task_id,
    write_json_atomic,
)
from nika.formal.spec_card import audit_spec_card, load_spec_card
from nika.workspace.workspace import (
    WorkspaceMount,
    _allowed_roots_for,
)

PROVE_AUDIT_SPEC = ToolSpec(
    name="prove_audit",
    description="按 G1-G4 审计形式化证明、反例固化、补丁膨胀与最优预算并给出停机结论",
    parameters={
        "type": "object",
        "properties": {
            "task_id": {
                "type": "string",
                "description": "任务 ID（默认当前任务 ID）",
            },
            "base_ref": {
                "type": "string",
                "description": "对比基线 git ref（默认空，按首触快照比对）",
            },
            "action": {
                "type": "string",
                "enum": ["audit", "record_round", "record_metrics", "confirm_review"],
                "description": "默认 audit；record_round 记录一轮评审打回",
            },
            "metrics": {
                "type": "object",
                "description": "record_metrics 时的实测指标（如 loc、e2e_ms）",
            },
            "verdict_summary": {"type": "string"},
            "evidence_level": {
                "type": "string",
                "enum": ["PROVED-DET", "TRACE-VERIFIED", "EVAL-EMPIRICAL"],
            },
            "unmodeled": {"type": "string"},
            "contract_change_reason": {"type": "string"},
        },
        "additionalProperties": True,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)

_CONTRACT_GLOBS = ("*_fsm.py", "*_state.js", "test_*formal*")
_DEF_RE = re.compile(r"^\s*(?:async\s+def\s+|def\s+|function\s+)", re.MULTILINE)
_SOLVER_CLAIM_RE = re.compile(r"\bz3\b|\btla\+\b|k-induction", re.IGNORECASE)
_OPTIMALITY_CLAIM_RE = re.compile(
    r"最小\s*DFA\s*下界|数学证明全局最优|minimal\s+dfa\s+lower\s+bound",
    re.IGNORECASE,
)
_BUDGET_NUM_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_]*)\s*(<=|>=|==|<|>)\s*([0-9]+(?:\.[0-9]+)?)\s*[a-zA-Z%]*"
)
_OPS: dict[str, Callable[[float, float], bool]] = {
    "<=": operator.le,
    ">=": operator.ge,
    "<": operator.lt,
    ">": operator.gt,
    "==": operator.eq,
}
_REVIEWER_ROLES = frozenset({"eval", "main", "top_talent"})


def is_prove_task_prompt(prompt: str, *, parent_is_prove: bool = False) -> bool:
    """Only explicit `/prove ...` input or prove-lineage children enter hard gates."""
    return bool(is_prove_prompt(prompt.strip())) or parent_is_prove


def _count_loc(text: str) -> int:
    return sum(1 for ln in text.splitlines() if ln.strip())


def _count_helpers(text: str) -> int:
    return len(_DEF_RE.findall(text))


def _is_contract_path(name: str) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in _CONTRACT_GLOBS)


def _code_signature(text: str) -> str:
    """AST dump for Python (catches helper-predicate edits); stripped lines for JS."""
    stripped = text.lstrip()
    if stripped.startswith(("//", "export ", "import ", "const ", "function ")):
        return "\n".join(ln.strip() for ln in text.splitlines() if ln.strip())
    try:
        return ast.dump(ast.parse(text))
    except SyntaxError:
        return "\n".join(ln.strip() for ln in text.splitlines() if ln.strip())


def _meaningful_reason(reason: str) -> bool:
    compact = "".join(reason.split())
    return len(compact) >= 15 and len(set(compact)) >= 6


def _budget_rules(opt: Mapping[str, Any]) -> list[tuple[str, str, float]]:
    rules: list[tuple[str, str, float]] = []
    for raw in opt.get("budgets") or ():
        if not isinstance(raw, Mapping):
            continue
        metric = str(raw.get("metric") or "").strip()
        op = str(raw.get("op") or "").strip()
        try:
            val = float(raw["value"])
        except (KeyError, TypeError, ValueError):
            continue
        if metric and op in _OPS:
            rules.append((metric, op, val))
    budget_text = str(opt.get("budget") or "")
    if "baseline" not in budget_text:
        for m in _BUDGET_NUM_RE.finditer(budget_text):
            rules.append((m.group(1), m.group(2), float(m.group(3))))
    return rules


def _run_pytest_refs(root: Path, refs: Sequence[str], timeout: float = 30.0) -> bool:
    if not refs:
        return False
    with tempfile.TemporaryDirectory(prefix="prove_g2_") as bt:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                f"--basetemp={bt}",
                *refs,
            ],
            cwd=str(root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        try:
            proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            return False
        return proc.returncode == 0


def _spec_claim_problems(
    root: Path, verdict: str, tier: str, loc_delta: int, states: int
) -> tuple[list[str], list[str]]:
    problems: list[str] = []
    warnings: list[str] = []
    probe_files = [
        p
        for base in (root, root / "tests")
        if base.is_dir()
        for p in base.iterdir()
        if p.is_file() and p.name.startswith(("test_", "check_", "verify_"))
    ]
    for p in probe_files:
        text = p.read_text(encoding="utf-8", errors="replace")
        has_print = bool(re.search(r"\bprint\s*\(|console\.log\s*\(", text))
        has_assert = bool(
            re.search(
                r"\bassert\b|strictEqual|process\.exit\(1\)|raise\s+AssertionError",
                text,
            )
        )
        if has_print and not has_assert:
            problems.append(f"PROBE_WITHOUT_ASSERT:{p.name}")
    if _SOLVER_CLAIM_RE.search(verdict):
        has_solver_artifact = any(
            p.suffix in {".smt2", ".tla", ".als"}
            or ("z3" in p.name.lower() and p.suffix == ".py")
            for p in root.rglob("*")
            if p.is_file() and ".git" not in p.parts and ".venv" not in p.parts
        )
        if not has_solver_artifact:
            problems.append("UNSOUND_SOLVER_CLAIM")
    if _OPTIMALITY_CLAIM_RE.search(verdict):
        has_proof_script = any(
            p.is_file()
            and p.suffix in {".py", ".mjs", ".tla", ".als"}
            and any(k in p.name.lower() for k in ("proof", "minimi", "lower_bound"))
            for p in root.rglob("*")
            if ".git" not in p.parts and ".venv" not in p.parts
        )
        if not has_proof_script:
            problems.append("UNSOUND_OPTIMALITY_CLAIM")
    if tier == "low" and (loc_delta > 200 or states > 2000):
        warnings.append("TIER_BUDGET_EXCEEDED")
    return problems, warnings


class ProveGateKeeper:
    """Per-workspace ledger + hard gates for `/prove` mode."""

    def __init__(self, root: Path, *, prove_tasks: set[str] | None = None) -> None:
        self.root = root.resolve()
        self.prove_tasks = prove_tasks if prove_tasks is not None else set()

    def _ledger_path(self, task_id: str) -> Path:
        return (
            self.root
            / ".nika"
            / "prove_ledger"
            / f"{validate_task_id(task_id)}.json"
        )

    def _load(self, task_id: str) -> dict[str, Any]:
        path = self._ledger_path(task_id)
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
        return {
            "task_id": task_id,
            "files": {},
            "events": [],
            "contract_events": [],
            "measurements": {},
            "review_rounds": 0,
            "audit_ok": False,
        }

    def _save(self, task_id: str, data: Mapping[str, Any]) -> None:
        write_json_atomic(self._ledger_path(task_id), data)

    def _rel(self, path: Path) -> str:
        try:
            return str(path.resolve().relative_to(self.root))
        except ValueError:
            return path.name

    def bind_author(self, task_id: str, session_id: str, *, role: str = "") -> None:
        if not task_id:
            return
        data = self._load(task_id)
        data.setdefault("author_session_id", session_id)
        data.setdefault("author_role", role)
        self._save(task_id, data)

    def record_spec(self, task_id: str, card: Mapping[str, Any]) -> None:
        data = self._load(task_id)
        data["tier"] = card.get("tier", "medium")
        data["optimality_contract"] = dict(card.get("optimality_contract") or {})
        files = data.setdefault("files", {})
        for raw in (card.get("scope") or {}).get("entrypoints") or ():
            p = (self.root / str(raw)).resolve()
            if p.is_file():
                text = p.read_text(encoding="utf-8", errors="replace")
                rel = self._rel(p)
                files.setdefault(
                    rel,
                    {
                        "baseline_loc": _count_loc(text),
                        "baseline_helpers": _count_helpers(text),
                        "current_loc": _count_loc(text),
                        "current_helpers": _count_helpers(text),
                        "baseline_sig": _code_signature(text),
                        "is_new": False,
                        "edits": 0,
                    },
                )
        self._save(task_id, data)

    def mark_prove_task(self, task_id: str) -> None:
        if task_id:
            self.prove_tasks.add(task_id)

    def contract_events(self, task_id: str) -> list[dict[str, Any]]:
        return list(self._load(task_id).get("contract_events") or ())

    def record_measurements(
        self, task_id: str, metrics: Mapping[str, Any]
    ) -> None:
        data = self._load(task_id)
        data.setdefault("measurements", {}).update(dict(metrics))
        self._save(task_id, data)

    def record_review_round(self, task_id: str) -> int:
        data = self._load(task_id)
        data["review_rounds"] = int(data.get("review_rounds") or 0) + 1
        self._save(task_id, data)
        return int(data["review_rounds"])

    def check_spec_contract(
        self,
        task_id: str,
        path: Path,
        *,
        content: str | None = None,
        before: str | None = None,
        reason: str = "",
    ) -> str:
        """Block unexplained edits to formal assertions, helper predicates, or FSM guards."""
        if load_spec_card(task_id, self.root) is None:
            return ""
        if not _is_contract_path(path.name) or before is None:
            return ""
        after = content
        if after is None and path.is_file():
            after = path.read_text(encoding="utf-8", errors="replace")
        if after is None or _code_signature(before) == _code_signature(after):
            return ""
        if not _meaningful_reason(reason):
            return (
                f"SPEC_CONTRACT_CHANGED: 检测到修改形式化断言/谓词/守卫（{path.name}）。"
                "请在 write/edit 参数中填写具体的 contract_change_reason（≥15字："
                "说明原保护什么、为何变更、是否放宽保护），并交独立会话盲审确认。"
            )
        data = self._load(task_id)
        data.setdefault("contract_events", []).append(
            {
                "code": "SPEC_CONTRACT_CHANGED",
                "path": self._rel(path),
                "reason": reason.strip(),
                "needs_blind_review": True,
                "blind_review_done": False,
            }
        )
        self._save(task_id, data)
        return ""

    def _refresh_accretion(self, data: dict[str, Any]) -> list[str]:
        """Recompute accretion from CURRENT snapshots (refactoring clears halt)."""
        files = data.get("files") or {}
        accreted: list[str] = []
        grown_existing = 0
        total_edits_existing = 0
        for rel, entry in files.items():
            if entry.get("is_new"):
                entry["accreted"] = False
                continue
            base_loc = int(entry.get("baseline_loc") or 0)
            cur_loc = int(entry.get("current_loc") or 0)
            edits = int(entry.get("edits") or 0)
            base_helpers = int(entry.get("baseline_helpers") or 0)
            cur_helpers = int(entry.get("current_helpers") or 0)
            grew = cur_loc > 2 * max(1, base_loc) or (
                base_helpers >= 2 and cur_helpers >= 2 * base_helpers
            )
            hit = bool(base_loc >= 20 and edits >= 6 and grew)
            entry["accreted"] = hit
            if hit:
                accreted.append(rel)
            if base_loc >= 20:
                total_edits_existing += edits
                if grew:
                    grown_existing += 1
        data["distributed_accreted"] = bool(
            grown_existing >= 3 and total_edits_existing >= 12
        )
        if data["distributed_accreted"] and not accreted:
            accreted.append("<distributed>")
        return accreted

    def track_edit(
        self,
        task_id: str,
        path: Path,
        *,
        content: str | None = None,
        before: str | None = None,
        action: str = "edit",
    ) -> str:
        """Record churn and return an advisory `[PATCH_ACCRETION_HALT]` warning.

        Per spec, editing itself does not crash/block; `prove_audit` enforces G3.
        """
        text = content
        if text is None and path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
        text = text or ""
        rel = self._rel(path)
        data = self._load(task_id)
        files = data.setdefault("files", {})
        loc = _count_loc(text)
        helpers = _count_helpers(text)
        entry = files.get(rel)
        if entry is None:
            is_new = not before
            base_loc = _count_loc(before) if before else loc
            base_helpers = _count_helpers(before) if before else helpers
            entry = {
                "baseline_loc": base_loc,
                "baseline_helpers": base_helpers,
                "current_loc": loc,
                "current_helpers": helpers,
                "baseline_sig": _code_signature(before if before else text),
                "is_new": is_new,
                "edits": 0 if action == "write" else 1,
            }
            files[rel] = entry
        else:
            entry["edits"] = int(entry.get("edits") or 0) + 1
            entry["current_loc"] = loc
            entry["current_helpers"] = helpers
        accreted = self._refresh_accretion(data)
        self._save(task_id, data)
        if rel in accreted or "<distributed>" in accreted:
            return (
                f"[PATCH_ACCRETION_HALT] 文件 {rel} 已修改 {entry['edits']} 次且行数"
                f" {entry['baseline_loc']} -> {loc}（>2x）：停止在下游堆特判，"
                "请回到 spec_card 检查是否修在了信息有损层，并重构到上游状态层；"
                "重构收敛后该告警自动解除。"
            )
        return ""

    def _contract_drift(self, data: Mapping[str, Any]) -> list[str]:
        """Catch contract-file edits that bypassed write/edit hooks (e.g. bash sed)."""
        drift: list[str] = []
        documented = {
            str(e.get("path")) for e in data.get("contract_events") or ()
        }
        for rel, entry in (data.get("files") or {}).items():
            if not _is_contract_path(Path(rel).name) or rel in documented:
                continue
            sig0 = str(entry.get("baseline_sig") or "")
            p = self.root / rel
            if not p.is_file():
                continue
            cur = p.read_text(encoding="utf-8", errors="replace")
            if sig0 and _code_signature(cur) != sig0 and not entry.get("is_new"):
                drift.append(rel)
        return drift

    def audit(
        self,
        task_id: str,
        *,
        base_ref: str = "",
        confirm_review: bool = False,
        session_id: str = "",
        role: str = "",
        verdict_summary: str = "",
    ) -> dict[str, Any]:
        data = self._load(task_id)
        card = load_spec_card(task_id, self.root)
        touched = list((data.get("files") or {}).keys())
        card_audit = audit_spec_card(
            task_id, root=self.root, touched_paths=touched
        )
        tier = str(card_audit.get("tier") or data.get("tier") or "medium")
        spec_ok = bool(card_audit["ok"])
        receipt = load_receipt(receipt_path_for(task_id, self.root / ".nika"))
        has_sm = bool(((card or {}).get("scope") or {}).get("state_machine"))
        opt_level = str(
            ((card or {}).get("optimality_contract") or {}).get("level") or "trace"
        )
        if receipt is not None:
            g1 = (
                receipt.ok
                and not receipt.truncated
                and not receipt.vacuous_proof
                and not receipt.mutants_survived
                and len(receipt.mutants_killed) >= 1
            )
        else:
            # Spec G1: state_check receipt OR a passing pytest suite (checked in G2)
            # when no finite state machine / det-level proof was contracted.
            g1 = bool(card is not None and not has_sm and opt_level != "det")

        refs: list[str] = []
        for inv in (card or {}).get("invariants") or ():
            ref = str(inv.get("check_ref") or "").strip()
            if ref and (self.root / ref.split("::", 1)[0]).is_file():
                refs.append(ref)
        if not refs:
            for p in sorted((self.root / "tests").glob("test_*formal*.py")):
                refs.append(str(p.relative_to(self.root)))
            for p in sorted(self.root.glob("test_*.py")):
                refs.append(p.name)
        g2 = _run_pytest_refs(self.root, refs) if (refs or tier != "low") else False

        accreted = self._refresh_accretion(data)
        g3 = not accreted and spec_ok

        opt = (card or {}).get("optimality_contract") or data.get(
            "optimality_contract"
        ) or {}
        wanted_metrics = [str(m) for m in opt.get("metrics") or ()]
        measured = data.get("measurements") or {}
        metrics_present = (
            all(m in measured for m in wanted_metrics)
            if wanted_metrics
            else bool(measured)
        )
        budget_ok = True
        for metric, op, limit in _budget_rules(opt):
            raw_val: Any = measured.get(metric)
            try:
                num = float(str(raw_val)) if raw_val is not None else float("nan")
            except (TypeError, ValueError):
                budget_ok = False
                break
            if not _OPS[op](num, limit):
                budget_ok = False
                break
        g4 = bool(metrics_present and budget_ok and card is not None)

        pending_review = [
            e
            for e in data.get("contract_events") or ()
            if e.get("needs_blind_review") and not e.get("blind_review_done")
        ]
        independent = (
            bool(session_id)
            and session_id != str(data.get("author_session_id") or "")
            and str(role) in _REVIEWER_ROLES
        )
        if confirm_review and pending_review and independent:
            for ev in pending_review:
                ev["blind_review_done"] = True
                ev["reviewer_session_id"] = session_id
                ev["reviewer_role"] = role
            pending_review = []
            self._save(task_id, data)
        drift = self._contract_drift(data)
        review_ok = not pending_review and not drift and card is not None

        loc_delta = sum(
            max(0, int(f.get("current_loc") or 0) - int(f.get("baseline_loc") or 0))
            for f in (data.get("files") or {}).values()
        )
        problems, warnings = _spec_claim_problems(
            self.root,
            verdict_summary,
            tier,
            loc_delta,
            receipt.reachable_states if receipt is not None else 0,
        )

        ok = bool(g1 and g2 and g3 and g4 and review_ok and not problems)
        stop_rounds = int(
            ((card or {}).get("optimality_contract") or {}).get("stop_rounds")
            or (1 if tier == "low" else 2 if tier == "medium" else 3)
        )
        rounds = int(data.get("review_rounds") or 0)
        if problems:
            decision = f"BLOCK: {', '.join(problems)}"
        elif not g3:
            decision = "BLOCK: PATCH_ACCRETION"
        elif ok:
            decision = "CLOSE"
        elif rounds >= stop_rounds:
            decision = f"STOP_ROUNDS_REACHED ({rounds}/{stop_rounds}) — escalate to user"
        else:
            decision = "CONTINUE"

        inv_pass = (
            sum(1 for v in receipt.invariants.values() if v == "PASS")
            if receipt is not None
            else 0
        )
        inv_total = len(receipt.invariants) if receipt is not None else 0
        mut_total = (
            len(receipt.mutants_killed) + len(receipt.mutants_survived)
            if receipt is not None
            else 0
        )
        det_line = (
            f"- [PROVED-DET] {receipt.target}: {receipt.reachable_states} states, "
            f"{inv_pass}/{inv_total} invariants PASS, "
            f"{len(receipt.mutants_killed)}/{mut_total} mutants killed, "
            f"truncated={receipt.truncated}."
            if receipt is not None and receipt.ok
            else "- [PROVED-DET] 无全绿确定性探索回执（或本任务无需有限状态机）。"
        )
        unmodeled = ", ".join(receipt.unmodeled_entrypoints) if receipt else "见 spec_card"
        summary_md = "\n".join(
            [
                f"# 证明与最简性摘要（task={task_id}, tier={tier}, decision={decision}）",
                "",
                "## 1. 确定性模型检测",
                det_line,
                "",
                "## 2. 轨迹与回归证据",
                f"- [TRACE-VERIFIED] pytest 实测：{', '.join(refs) or '未找到'} -> {'PASS' if g2 else 'FAIL'}",
                "",
                "## 3. 工程与经验指标",
                f"- [EVAL-EMPIRICAL] 实测指标：{json.dumps(measured, ensure_ascii=False) or '未记录'}",
                f"- 未建模入口（未证明）：{unmodeled}",
                "",
                "## 4. 四道门禁",
                f"- G1 证明有效：{'PASS' if g1 else 'FAIL'}",
                f"- G2 反例固化：{'PASS' if g2 else 'FAIL'}",
                f"- G3 复杂度与膨胀：{'PASS' if g3 else 'BLOCK: PATCH_ACCRETION'}",
                f"- G4 最优性预算：{'PASS' if g4 else 'FAIL'}",
            ]
        )
        data["audit_ok"] = ok
        self._save(task_id, data)
        return {
            "ok": ok,
            "decision": decision,
            "task_id": task_id,
            "tier": tier,
            "stop_rounds": stop_rounds,
            "problems": problems,
            "warnings": warnings,
            "spec_findings": card_audit["findings"],
            "undocumented_contract_drift": drift,
            "gates": {
                "G1_proof_valid": bool(g1),
                "G2_counterexample_tests": bool(g2),
                "G3_no_patch_accretion": bool(g3),
                "G4_optimality_budget": bool(g4),
                "contract_blind_review": bool(review_ok),
            },
            "accreted_files": accreted,
            "summary_md": summary_md,
        }

    def pre_tool_gate(
        self,
        tool_name: str,
        args: Mapping[str, Any],
        task_id: str,
        *,
        session_id: str = "",
    ) -> str:
        """Return non-empty block reason for `/prove` guard hooks."""
        del session_id
        if not task_id or task_id not in self.prove_tasks:
            return ""
        card = load_spec_card(task_id, self.root)
        if tool_name in {"write", "edit"}:
            if card is None:
                return (
                    "PROVE_FRAME_REQUIRED: /prove Beat 1 (Frame) 必须先调用 "
                    "spec_card(action='init') 锁定范围、不变式与最优口径，再改代码。"
                )
            card_audit = audit_spec_card(task_id, root=self.root)
            if not card_audit["ok"]:
                codes = ", ".join(f["code"] for f in card_audit["findings"])
                return f"SPEC_CARD_INVALID: {codes}；请先补全/修正 spec_card 再改代码。"
            raw_path = str(args.get("path") or "")
            target = (self.root / raw_path).resolve()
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
            blocked = self.check_spec_contract(
                task_id, target, content=after, before=before, reason=reason
            )
            if blocked:
                return blocked
            self.track_edit(
                task_id, target, content=after, before=before, action=tool_name
            )
            return ""
        if tool_name == "report_task" and str(args.get("status") or "") in {
            "done",
            "handoff",
        }:
            if card is None:
                return "PROVE_FRAME_REQUIRED: 请先 spec_card(action='init') 再收尾。"
            if not self._load(task_id).get("audit_ok"):
                return (
                    "PROVE_CLOSE_REQUIRED: /prove Beat 4 (Close) 需要 prove_audit "
                    "四道门禁全绿（或达到 stop_rounds 上限向用户拍板）后才能结束任务。"
                )
        return ""


class ProveGateRouter:
    """Resolve a `ProveGateKeeper` per session root (never a global singleton root)."""

    def __init__(
        self,
        runtime: NikaToolRuntime,
        mount: WorkspaceMount | None = None,
        *,
        default_root: Path | None = None,
    ) -> None:
        self.runtime = runtime
        self.mount = mount
        self.default_root = (default_root or Path.cwd()).resolve()
        self.prove_tasks: set[str] = set()
        self._keepers: dict[Path, ProveGateKeeper] = {}

    def keeper_for(self, session_id: str = "") -> ProveGateKeeper:
        if self.mount is not None and session_id:
            roots = _allowed_roots_for(self.runtime, session_id, self.mount)
            root = roots[0] if roots else self.default_root
        else:
            root = self.default_root
        keeper = self._keepers.get(root)
        if keeper is None:
            keeper = ProveGateKeeper(root, prove_tasks=self.prove_tasks)
            self._keepers[root] = keeper
        return keeper

    def mark_prove_task(
        self,
        task_id: str,
        session_id: str = "",
        *,
        role: str = "",
    ) -> None:
        self.prove_tasks.add(task_id)
        self.keeper_for(session_id).bind_author(task_id, session_id, role=role)

    def pre_tool_gate(
        self,
        tool_name: str,
        args: Mapping[str, Any],
        task_id: str,
        *,
        session_id: str = "",
    ) -> str:
        return self.keeper_for(session_id).pre_tool_gate(
            tool_name, args, task_id, session_id=session_id
        )

    def record_measurements(
        self, task_id: str, metrics: Mapping[str, Any], *, session_id: str = ""
    ) -> None:
        self.keeper_for(session_id).record_measurements(task_id, metrics)

    async def hook(
        self,
        tool_name: str,
        args: Mapping[str, Any],
        session_id: str,
        task_id: str,
    ) -> tuple[bool, str]:
        if not task_id or task_id not in self.prove_tasks:
            return True, ""
        keeper = self.keeper_for(session_id)
        msg = keeper.pre_tool_gate(
            tool_name, args, task_id, session_id=session_id
        )
        return (False, msg) if msg else (True, "")


def run_prove_audit(
    args: Mapping[str, Any],
    *,
    root: Path,
    default_task_id: str = "",
    session_id: str = "",
    role: str = "",
) -> dict[str, Any]:
    task_id = validate_task_id(str(args.get("task_id") or default_task_id))
    keeper = ProveGateKeeper(root)
    action = str(args.get("action") or "audit")
    if action == "record_round":
        rounds = keeper.record_review_round(task_id)
        return {"ok": True, "task_id": task_id, "review_rounds": rounds}
    if action == "record_metrics":
        metrics = args.get("metrics") or {}
        if not isinstance(metrics, Mapping):
            raise ValueError("metrics must be an object")
        keeper.record_measurements(task_id, metrics)
        return {"ok": True, "task_id": task_id, "measurements": dict(metrics)}
    # Identity ALWAYS comes from trusted caller context (ToolContext/SessionIdentity),
    # never from model-supplied tool arguments (prevents author spoofing role="eval").
    sid = session_id.strip()
    r = role.strip()
    reason = str(
        args.get("contract_change_reason") or args.get("reason") or ""
    ).strip()
    if reason and action == "audit":
        # Document a contract change made out-of-band (e.g. via bash) with reason.
        for rel in keeper._contract_drift(keeper._load(task_id)):
            if _meaningful_reason(reason):
                data = keeper._load(task_id)
                data.setdefault("contract_events", []).append(
                    {
                        "code": "SPEC_CONTRACT_CHANGED",
                        "path": rel,
                        "reason": reason,
                        "needs_blind_review": True,
                        "blind_review_done": False,
                    }
                )
                keeper._save(task_id, data)
    return keeper.audit(
        task_id,
        base_ref=str(args.get("base_ref") or ""),
        confirm_review=action == "confirm_review" or bool(args.get("confirm_review")),
        session_id=sid,
        role=r,
        verdict_summary=str(args.get("verdict_summary") or ""),
    )


def install_prove_guard(
    runtime: NikaToolRuntime,
    mount_or_root: WorkspaceMount | Path,
    *,
    keeper: ProveGateKeeper | None = None,
) -> ProveGateRouter:
    """Attach `/prove` + contract/accretion hard gates to a NikaToolRuntime."""
    if keeper is not None:
        router = ProveGateRouter(runtime, default_root=keeper.root)
        router._keepers[keeper.root] = keeper
        router.prove_tasks = keeper.prove_tasks
    elif isinstance(mount_or_root, WorkspaceMount):
        router = ProveGateRouter(runtime, mount_or_root)
    else:
        router = ProveGateRouter(runtime, default_root=Path(mount_or_root))
    runtime.add_guard_hook(router.hook)
    return router


def register_prove_audit_tool(
    runtime: NikaToolRuntime, mount: WorkspaceMount
) -> None:
    def _handle(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        roots = _allowed_roots_for(runtime, ctx.session_id, mount)
        if not roots:
            raise PermissionError("No permitted roots for prove_audit")
        ident = runtime.get_identity(ctx.session_id)
        task_id = ident.task_id if ident is not None else ""
        role = str(ident.specialist) if ident is not None else ""
        result = run_prove_audit(
            args,
            root=roots[0],
            default_task_id=task_id,
            session_id=ctx.session_id,
            role=role,
        )
        return Completed(json.dumps(result, ensure_ascii=False))

    runtime.register(
        PROVE_AUDIT_SPEC,
        _handle,
        roles=["main", "coder", "top_talent", "eval"],
    )
