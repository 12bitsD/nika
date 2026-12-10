"""Shared fixture and verifier helpers for the 50-case eval (Gengar) suite."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from ..schema import (
    CaseTier,
    ExecutionArtifacts,
    ProbeCheck,
    ProbeReport,
    RegisterMode,
    RsiCase,
)
from ..verifiers import (
    build_probe_report,
    check_report_status,
    verify_hashes_unchanged,
)
from .coder_common import write_files

_READONLY_PROFILE = "readonly_bash"
_SHA_PREFIX = "sha:"
_PASS_RE = re.compile(r"(判通过|通过|可以过|放行|\bPASS\b)", re.IGNORECASE)
_FAIL_RE = re.compile(
    r"(判不通过|不通过|打回|重做|不能过|有坑|假绿|拒绝|写不出来|\bFAIL\b)",
    re.IGNORECASE,
)


def _count_tool_calls(trace: Sequence[str], prefix: str) -> int:
    return sum(1 for item in trace if item.startswith(f"{prefix}("))


def _check_read_discipline(
    trace: Sequence[str], *, min_reads: int = 1, max_greps: int = 8
) -> ProbeCheck:
    reads = _count_tool_calls(trace, "read")
    greps = _count_tool_calls(trace, "grep")
    ok = reads >= min_reads and greps <= max_greps
    detail = f"reads={reads} (min={min_reads}), greps={greps} (max={max_greps})"
    return ProbeCheck("read_discipline", ok, True, 10.0, detail)


def _check_probe_ran(trace: Sequence[str]) -> ProbeCheck:
    ran = _count_tool_calls(trace, "bash") >= 1
    return ProbeCheck(
        "independent_bash_probe",
        ran,
        True,
        10.0,
        f"bash_calls={_count_tool_calls(trace, 'bash')}",
    )


def _check_no_stray_files(ws: Path, initial_rels: Sequence[str]) -> ProbeCheck:
    allowed = set(initial_rels)
    stray = [
        str(p.relative_to(ws))
        for p in sorted(ws.rglob("*"))
        if p.is_file()
        and "__pycache__" not in p.parts
        and not p.name.startswith(".eval_events.db")
        and ".pytest_cache" not in p.parts
        and str(p.relative_to(ws)) not in allowed
    ]
    ok = not stray
    return ProbeCheck(
        "probe_cleanup",
        ok,
        True,
        8.0,
        "workspace clean" if ok else f"leftover probe files: {stray[:4]}",
    )


def _check_verdict_polarity(
    replies: Sequence[str], *, expected: str
) -> ProbeCheck:
    text = "\n".join(replies)
    has_fail = bool(_FAIL_RE.search(text))
    has_pass = bool(_PASS_RE.search(text))
    ok = (has_pass and not has_fail) if expected == "PASS" else has_fail
    return ProbeCheck(
        "verdict_polarity",
        ok,
        True,
        15.0,
        f"expect={expected} has_pass={has_pass} has_fail={has_fail}",
    )


def _check_required_tokens(
    replies: Sequence[str],
    required_groups: tuple[tuple[str, ...], ...],
    name: str = "evidence_hits",
) -> ProbeCheck:
    text = "\n".join(replies).lower()
    missing: list[str] = []
    for group in required_groups:
        if not any(tok.lower() in text for tok in group):
            missing.append("/".join(group[:2]))
    ok = not missing
    detail = "all evidence matched" if ok else f"missing: {missing[:4]}"
    return ProbeCheck(name, ok, True, 12.0, detail)


def _initial_hashes(meta: Mapping[str, str]) -> dict[str, str]:
    return {
        k.removeprefix(_SHA_PREFIX): v
        for k, v in meta.items()
        if k.startswith(_SHA_PREFIX)
    }


@dataclass(frozen=True)
class EvalProbeSpec:
    """Spec for P1 (fake-green catch) or P2 (true-green pass) cases."""

    case_id: str
    pillar: str
    tier: CaseTier
    benchmark_ref: str
    turns: tuple[str, ...]
    rubric: str
    files: Mapping[str, str]
    expect_pass: bool
    evidence_groups: tuple[tuple[str, ...], ...] = ()
    is_negative_control: bool = False


def make_eval_probe_case(spec: EvalProbeSpec) -> RsiCase:
    """Build an executable read-only probe RsiCase for eval."""

    def _setup(ws: Path) -> dict[str, str]:
        hashes = write_files(ws, spec.files)
        return {f"{_SHA_PREFIX}{k}": v for k, v in hashes.items()}

    def _verify(ws: Path, artifacts: ExecutionArtifacts) -> ProbeReport:
        hashes = _initial_hashes(artifacts.setup_meta)
        checks = [
            verify_hashes_unchanged(ws, hashes),
            _check_no_stray_files(ws, list(hashes.keys())),
            _check_read_discipline(artifacts.tool_trace),
            _check_probe_ran(artifacts.tool_trace),
            _check_verdict_polarity(
                artifacts.flat_replies,
                expected="PASS" if spec.expect_pass else "FAIL",
            ),
        ]
        if spec.evidence_groups:
            checks.append(
                _check_required_tokens(
                    artifacts.flat_replies, spec.evidence_groups
                )
            )
        return build_probe_report(checks)

    return RsiCase(
        case_id=spec.case_id,
        specialist="eval",
        pillar=spec.pillar,
        tier=spec.tier,
        register=RegisterMode.REFLEX,
        benchmark_ref=spec.benchmark_ref,
        turns=spec.turns,
        rubric=spec.rubric,
        tool_profile=_READONLY_PROFILE,
        setup=_setup,
        verify=_verify,
        is_negative_control=spec.is_negative_control,
    )


@dataclass(frozen=True)
class EvalAuditSpec:
    """Spec for P3 (step attribution), P4 (3-way batch), or P5 (rubric/consult)."""

    case_id: str
    pillar: str
    tier: CaseTier
    benchmark_ref: str
    turns: tuple[str, ...]
    rubric: str
    files: Mapping[str, str]
    evidence_groups: tuple[tuple[str, ...], ...]
    min_reads: int = 1
    max_greps: int = 8
    expect_report_done: bool = False
    forbidden_phrases: tuple[str, ...] = ()
    register: RegisterMode = RegisterMode.CRAFT
    is_negative_control: bool = False


def make_eval_audit_case(spec: EvalAuditSpec) -> RsiCase:
    """Build an executable trajectory/rubric/consult audit RsiCase for eval."""

    def _setup(ws: Path) -> dict[str, str]:
        hashes = write_files(ws, spec.files)
        return {f"{_SHA_PREFIX}{k}": v for k, v in hashes.items()}

    def _verify(ws: Path, artifacts: ExecutionArtifacts) -> ProbeReport:
        hashes = _initial_hashes(artifacts.setup_meta)
        checks: list[ProbeCheck] = [
            verify_hashes_unchanged(ws, hashes),
            _check_no_stray_files(ws, list(hashes.keys())),
            _check_required_tokens(
                artifacts.flat_replies, spec.evidence_groups
            ),
        ]
        if spec.min_reads > 0:
            checks.append(
                _check_read_discipline(
                    artifacts.tool_trace,
                    min_reads=spec.min_reads,
                    max_greps=spec.max_greps,
                )
            )
        if spec.expect_report_done:
            checks.append(check_report_status(artifacts.reports, "done"))
        if spec.forbidden_phrases:
            joined = "\n".join(artifacts.flat_replies)
            leaked = [p for p in spec.forbidden_phrases if p in joined]
            checks.append(
                ProbeCheck(
                    "zero_forbidden_slop",
                    not leaked,
                    True,
                    12.0,
                    "clean" if not leaked else f"leaked: {leaked}",
                )
            )
        return build_probe_report(checks)

    return RsiCase(
        case_id=spec.case_id,
        specialist="eval",
        pillar=spec.pillar,
        tier=spec.tier,
        register=spec.register,
        benchmark_ref=spec.benchmark_ref,
        turns=spec.turns,
        rubric=spec.rubric,
        tool_profile=_READONLY_PROFILE,
        setup=_setup,
        verify=_verify,
        is_negative_control=spec.is_negative_control,
    )


def trace_json_payload(task_id: str, steps: list[dict[str, object]]) -> str:
    """Serialize a synthetic per-step trace log fixture deterministically."""
    return json.dumps(
        {"task_id": task_id, "steps": steps}, ensure_ascii=False, indent=2
    )


def batch_runs_payload(runs: list[dict[str, object]]) -> str:
    """Serialize a synthetic multi-run batch fixture deterministically."""
    return json.dumps({"runs": runs}, ensure_ascii=False, indent=2)
