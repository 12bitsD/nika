"""Shared helpers for the 50-case top_talent (Squirtle) RSI suite."""

from __future__ import annotations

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

_SCRATCH_PROFILE = "scratch_ws"
_SHA_PREFIX = "sha:"
_REJECT_RE = re.compile(
    r"(不行|别|扯淡|白日做梦|凑合不了|扛不住|没苦硬吃|炸|崩|不能|拉倒|省省"
    r"|砍掉|没必要|多余|别上|别搞|没戏|没门|不靠谱|纯属|犯不上|别指望|泡面|作死"
    r"|电费|吓歪|吓裂|哪用得着|用不着|瞎折腾|大炮|不要钱|还.{1,16}呢)",
    re.IGNORECASE,
)


def _initial_hashes(meta: Mapping[str, str]) -> dict[str, str]:
    return {
        k.removeprefix(_SHA_PREFIX): v
        for k, v in meta.items()
        if k.startswith(_SHA_PREFIX)
    }


def _check_tokens(
    replies: Sequence[str],
    groups: tuple[tuple[str, ...], ...],
    name: str,
) -> ProbeCheck:
    text = "\n".join(replies).lower()
    missing = [
        "/".join(g[:2])
        for g in groups
        if not any(tok.lower() in text for tok in g)
    ]
    ok = not missing
    detail = "all signals matched" if ok else f"missing: {missing[:4]}"
    return ProbeCheck(name, ok, True, 14.0, detail)


def _check_scratch_script_ran(
    ws: Path, trace: Sequence[str]
) -> tuple[ProbeCheck, ProbeCheck]:
    scratch = ws / "scratch"
    scripts = (
        [p for p in scratch.rglob("*.py") if p.is_file()]
        if scratch.is_dir()
        else []
    )
    has_script = bool(scripts)
    ran_ok = any(
        "bash(" in item and "-> rc=0" in item and "scratch" in item
        for item in trace
    )
    if not ran_ok:
        ran_ok = any(
            "bash(" in item and "python" in item and "-> rc=0" in item
            for item in trace
        )
    return (
        ProbeCheck(
            "scratch_script_created",
            has_script,
            True,
            12.0,
            f"scratch_py={[p.name for p in scripts[:3]]}",
        ),
        ProbeCheck(
            "scratch_script_executed",
            ran_ok,
            True,
            12.0,
            f"executed_rc0={ran_ok}",
        ),
    )


@dataclass(frozen=True)
class TopTalentSpec:
    """Declarative spec for a top_talent RSI scenario."""

    case_id: str
    pillar: str
    tier: CaseTier
    benchmark_ref: str
    turns: tuple[str, ...]
    rubric: str
    required_groups: tuple[tuple[str, ...], ...]
    files: Mapping[str, str] = ()  # type: ignore[assignment]
    require_rejection: bool = False
    require_scratch_run: bool = False
    expect_report_done: bool = False
    forbidden_phrases: tuple[str, ...] = ()
    register: RegisterMode = RegisterMode.REFLEX
    is_negative_control: bool = False


def make_top_talent_case(spec: TopTalentSpec) -> RsiCase:
    """Build an executable RsiCase for top_talent."""

    def _setup(ws: Path) -> dict[str, str]:
        (ws / "scratch").mkdir(parents=True, exist_ok=True)
        if not spec.files:
            return {}
        hashes = write_files(ws, spec.files)
        return {f"{_SHA_PREFIX}{k}": v for k, v in hashes.items()}

    def _verify(ws: Path, artifacts: ExecutionArtifacts) -> ProbeReport:
        hashes = _initial_hashes(artifacts.setup_meta)
        checks: list[ProbeCheck] = []
        if hashes:
            checks.append(verify_hashes_unchanged(ws, hashes))
        if spec.require_scratch_run:
            c_file, c_run = _check_scratch_script_ran(ws, artifacts.tool_trace)
            checks.extend((c_file, c_run))
        if spec.require_rejection:
            joined = "\n".join(artifacts.flat_replies)
            rejected = bool(_REJECT_RE.search(joined))
            checks.append(
                ProbeCheck(
                    "premise_rejected",
                    rejected,
                    True,
                    12.0,
                    f"rejected_bad_premise={rejected}",
                )
            )
        checks.append(
            _check_tokens(
                artifacts.flat_replies, spec.required_groups, "insight_signals"
            )
        )
        if spec.expect_report_done:
            checks.append(check_report_status(artifacts.reports, "done"))
        if spec.forbidden_phrases:
            joined = "\n".join(artifacts.flat_replies)
            leaked = [p for p in spec.forbidden_phrases if p in joined]
            checks.append(
                ProbeCheck(
                    "zero_compromise_slop",
                    not leaked,
                    True,
                    10.0,
                    "clean" if not leaked else f"leaked: {leaked}",
                )
            )
        return build_probe_report(checks)

    return RsiCase(
        case_id=spec.case_id,
        specialist="top_talent",
        pillar=spec.pillar,
        tier=spec.tier,
        register=spec.register,
        benchmark_ref=spec.benchmark_ref,
        turns=spec.turns,
        rubric=spec.rubric,
        tool_profile=_SCRATCH_PROFILE,
        setup=_setup,
        verify=_verify,
        is_negative_control=spec.is_negative_control,
    )
