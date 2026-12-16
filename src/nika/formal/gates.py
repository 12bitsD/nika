"""`prove_audit` convergence gate, `SPEC_CONTRACT_CHANGED`, `PATCH_ACCRETION_HALT`.

Maintains a per-task JSON ledger under `.nika/prove_ledger/<task_id>.json`
(never touching SQLite or `db_migrations.py`). Low-risk UI/copy tasks close in
one round; medium/high tasks must pass G1-G4 before `/prove` allows completion.
"""

from __future__ import annotations

import fnmatch
import json
import re
import subprocess
from collections import Counter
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

from nika.core.tools import NikaToolRuntime
from nika.formal.receipt import (
    load_receipt,
    receipt_path_for,
    validate_task_id,
    write_json_atomic,
)
from nika.formal.spec_card import load_spec_card
from nika.workspace.workspace import WorkspaceMount, _allowed_roots_for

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
                "description": "对比基线 git ref（默认 origin/main）",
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
        },
        "additionalProperties": True,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)

_CONTRACT_GLOBS = ("*_fsm.py", "*_state.js", "test_*formal*")
_DEF_RE = re.compile(r"^\s*(?:async\s+def\s+|def\s+|function\s+)", re.MULTILINE)
_GUARD_TOKEN_RE = re.compile(
    r"^\s*(?:assert\b|if\b|elif\b)|\b(?:TERMINAL_[A-Z_]*|max_states|MAX_STATES|INV-\d+)\b"
)


def _count_loc(text: str) -> int:
    return sum(1 for ln in text.splitlines() if ln.strip())


def _count_helpers(text: str) -> int:
    return len(_DEF_RE.findall(text))


def _is_contract_path(name: str) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in _CONTRACT_GLOBS)


def _sensitive_lines(text: str) -> Counter[str]:
    return Counter(
        ln.strip() for ln in text.splitlines() if _GUARD_TOKEN_RE.search(ln)
    )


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
        """Return a blocking message if locked assertions/guards changed silently."""
        if load_spec_card(task_id, self.root) is None:
            return ""
        if not _is_contract_path(path.name) or before is None:
            return ""
        after = content
        if after is None and path.is_file():
            after = path.read_text(encoding="utf-8", errors="replace")
        if after is None:
            return ""
        removed = _sensitive_lines(before) - _sensitive_lines(after)
        if not removed:
            return ""
        if len(reason.strip()) < 8:
            return (
                f"SPEC_CONTRACT_CHANGED: 检测到修改形式化断言/守卫（{path.name}）。"
                "请在 write/edit 参数中填写 contract_change_reason（说明原保护什么、"
                "为何变更、是否放宽保护），并交独立盲审。"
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

    def track_edit(
        self,
        task_id: str,
        path: Path,
        *,
        content: str | None = None,
        before: str | None = None,
        action: str = "edit",
    ) -> str:
        """Track per-file edit churn; halt when >=6 edits and >2x growth."""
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
            base_loc = _count_loc(before) if before else loc
            base_helpers = _count_helpers(before) if before else helpers
            entry = {
                "baseline_loc": base_loc,
                "baseline_helpers": base_helpers,
                "current_loc": loc,
                "current_helpers": helpers,
                "edits": 0 if action == "write" and not before else 1,
            }
            files[rel] = entry
        else:
            entry["edits"] = int(entry.get("edits") or 0) + 1
            entry["current_loc"] = loc
            entry["current_helpers"] = helpers
        base_loc = max(1, int(entry.get("baseline_loc") or 1))
        base_helpers = int(entry.get("baseline_helpers") or 0)
        grew = loc > 2 * base_loc or (
            base_helpers >= 1 and helpers >= 2 * base_helpers
        )
        if int(entry["edits"]) >= 6 and grew:
            msg = (
                f"BLOCK: PATCH_ACCRETION_HALT — 文件 {rel} 已修改 {entry['edits']} 次，"
                f"行数 {entry['baseline_loc']} -> {loc}（>2x）。"
                "停止局部叠补丁，回到信息完整的上游状态转移层重构。"
            )
            data.setdefault("events", []).append(
                {
                    "code": "PATCH_ACCRETION_HALT",
                    "path": rel,
                    "edits": entry["edits"],
                    "baseline_loc": entry["baseline_loc"],
                    "current_loc": loc,
                }
            )
            self._save(task_id, data)
            return msg
        self._save(task_id, data)
        return ""

    def _regression_test_evidence(
        self, card: Mapping[str, Any] | None, base_ref: str
    ) -> list[str]:
        candidates: list[Path] = []
        for inv in (card or {}).get("invariants") or ():
            ref = str(inv.get("check_ref") or "").split("::", 1)[0].strip()
            if ref.endswith(".py"):
                candidates.append(self.root / ref)
        tests_dir = self.root / "tests"
        if tests_dir.is_dir():
            candidates.extend(sorted(tests_dir.glob("test_*formal*.py")))
        found: list[str] = []
        seen: set[Path] = set()
        for p in candidates:
            rp = p.resolve()
            if rp in seen or not p.is_file():
                continue
            seen.add(rp)
            text = p.read_text(encoding="utf-8", errors="replace")
            if "def test_" not in text or "assert" not in text:
                continue
            if base_ref and (self.root / ".git").exists():
                proc = subprocess.run(
                    ["git", "-C", str(self.root), "diff", "--quiet", base_ref, "--", str(p)],
                    capture_output=True,
                    check=False,
                )
                if proc.returncode == 0:
                    continue
            found.append(self._rel(p))
        return found

    def audit(
        self,
        task_id: str,
        *,
        base_ref: str = "origin/main",
        confirm_review: bool = False,
    ) -> dict[str, Any]:
        data = self._load(task_id)
        card = load_spec_card(task_id, self.root)
        tier = str((card or {}).get("tier") or data.get("tier") or "medium")
        receipt = load_receipt(receipt_path_for(task_id, self.root / ".nika"))
        has_sm = bool(((card or {}).get("scope") or {}).get("state_machine"))
        if receipt is not None:
            g1 = (
                receipt.ok
                and not receipt.truncated
                and not receipt.vacuous_proof
                and not receipt.mutants_survived
                and len(receipt.mutants_killed) >= 1
            )
        else:
            g1 = tier == "low" and not has_sm

        tests_found = self._regression_test_evidence(card, base_ref)
        g2 = bool(tests_found) or (tier == "low" and card is not None)

        halted = any(
            e.get("code") == "PATCH_ACCRETION_HALT"
            for e in data.get("events") or ()
        )
        rounds = int(data.get("review_rounds") or 0)
        accreted_files = [
            rel
            for rel, f in (data.get("files") or {}).items()
            if rounds >= 2
            and (
                int(f.get("current_loc") or 0)
                >= 2 * max(1, int(f.get("baseline_loc") or 1))
                or (
                    int(f.get("baseline_helpers") or 0) >= 1
                    and int(f.get("current_helpers") or 0)
                    >= 2 * int(f.get("baseline_helpers") or 1)
                )
            )
        ]
        g3 = not halted and not accreted_files

        wanted_metrics = list(
            ((card or {}).get("optimality_contract") or data.get("optimality_contract") or {}).get(
                "metrics"
            )
            or ()
        )
        measured = data.get("measurements") or {}
        g4 = (
            all(m in measured for m in wanted_metrics)
            if wanted_metrics
            else tier == "low"
        )
        pending_review = [
            e
            for e in data.get("contract_events") or ()
            if e.get("needs_blind_review") and not e.get("blind_review_done")
        ]
        if confirm_review and pending_review:
            for ev in pending_review:
                ev["blind_review_done"] = True
            pending_review = []
            self._save(task_id, data)
        review_ok = not pending_review or tier == "low"

        ok = bool(g1 and g2 and g3 and g4 and review_ok)
        stop_rounds = int(
            ((card or {}).get("optimality_contract") or {}).get("stop_rounds")
            or (1 if tier == "low" else 2 if tier == "medium" else 3)
        )
        if not g3:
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
                f"- [TRACE-VERIFIED] 回归测试：{', '.join(tests_found) or '未找到'}",
                "",
                "## 3. 工程与经验指标",
                f"- [EVAL-EMPIRICAL] 实测指标：{json.dumps(measured, ensure_ascii=False) or '未记录'}",
                f"- 未建模入口（未证明）：{unmodeled}",
                "",
                "## 4. 四道门禁",
                f"- G1 证明有效：{'PASS' if g1 else 'FAIL'}",
                f"- G2 反例固化：{'PASS' if g2 else 'FAIL'}",
                f"- G3 复杂度与膨胀：{'PASS' if g3 else 'BLOCK: PATCH_ACCRETION'}",
                f"- G4 最优性预算：{'PASS' if g4 else 'PENDING_MEASUREMENT'}",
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
            "gates": {
                "G1_proof_valid": bool(g1),
                "G2_counterexample_tests": bool(g2),
                "G3_no_patch_accretion": bool(g3),
                "G4_optimality_budget": bool(g4),
                "contract_blind_review": bool(review_ok),
            },
            "accreted_files": accreted_files,
            "summary_md": summary_md,
        }

    def pre_tool_gate(
        self,
        tool_name: str,
        args: Mapping[str, Any],
        task_id: str,
    ) -> str:
        """Return non-empty block reason for `/prove` guard hooks."""
        if not task_id or task_id not in self.prove_tasks:
            return ""
        card = load_spec_card(task_id, self.root)
        if tool_name in {"write", "edit"}:
            if card is None:
                return (
                    "PROVE_FRAME_REQUIRED: /prove Beat 1 (Frame) 必须先调用 "
                    "spec_card(action='init') 锁定范围、不变式与最优口径，再改代码。"
                )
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
            return self.track_edit(
                task_id,
                target,
                content=after,
                before=before,
                action=tool_name,
            )
        if tool_name == "report_task" and str(args.get("status") or "") == "done":
            if card is None:
                return "PROVE_FRAME_REQUIRED: 请先 spec_card(action='init') 再收尾。"
            if not self._load(task_id).get("audit_ok"):
                return (
                    "PROVE_CLOSE_REQUIRED: /prove Beat 4 (Close) 需要 prove_audit "
                    "四道门禁全绿（或达到 stop_rounds 上限向用户拍板）后才能 report_task(done)。"
                )
        return ""


def run_prove_audit(
    args: Mapping[str, Any], *, root: Path, default_task_id: str = ""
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
    return keeper.audit(
        task_id,
        base_ref=str(args.get("base_ref") or ""),
        confirm_review=action == "confirm_review" or bool(args.get("confirm_review")),
    )


def install_prove_guard(
    runtime: NikaToolRuntime, root: Path, *, keeper: ProveGateKeeper | None = None
) -> ProveGateKeeper:
    """Attach `/prove` + contract/accretion hard gates to a NikaToolRuntime."""
    gate = keeper if keeper is not None else ProveGateKeeper(root)

    async def _hook(
        tool_name: str,
        args: Mapping[str, Any],
        session_id: str,
        task_id: str,
    ) -> tuple[bool, str]:
        del session_id
        msg = gate.pre_tool_gate(tool_name, args, task_id)
        return (False, msg) if msg else (True, "")

    runtime.add_guard_hook(_hook)
    return gate


def register_prove_audit_tool(
    runtime: NikaToolRuntime, mount: WorkspaceMount
) -> None:
    def _handle(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        roots = _allowed_roots_for(runtime, ctx.session_id, mount)
        if not roots:
            raise PermissionError("No permitted roots for prove_audit")
        ident = runtime.get_identity(ctx.session_id)
        task_id = ident.task_id if ident is not None else ""
        result = run_prove_audit(args, root=roots[0], default_task_id=task_id)
        return Completed(json.dumps(result, ensure_ascii=False))

    runtime.register(
        PROVE_AUDIT_SPEC,
        _handle,
        roles=["main", "coder", "top_talent", "eval"],
    )
