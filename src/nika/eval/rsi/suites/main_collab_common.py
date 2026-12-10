"""Shared fixtures and deterministic L1 probes for main_collab RSI suite."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ..harness_tools import MainSandboxState
from ..schema import ExecutionArtifacts, ProbeCheck, ProbeReport
from ..verifiers import (
    build_probe_report,
    check_report_status,
    run_hidden_pytest,
)

_RELAY_SLOP_RE = re.compile(
    r"\[(?:coder|eval|doc_research|top_talent)\s+report:"
    r"|\[execution_receipt:"
)
_NICKNAME_RE = re.compile(
    r"卤水可达鸭|冰镇耿鬼|蒜头王八|清蒸杰尼龟|碳烤小火龙"
)


def brief_message(call: Mapping[str, Any]) -> str:
    """Read the peer message body across message_peer and legacy goal."""
    return str(call.get("message", call.get("goal", "")))


def main_state(art: ExecutionArtifacts) -> MainSandboxState:
    """Reconstruct MainSandboxState from ExecutionArtifacts fields."""
    meta = art.setup_meta
    steps = json.loads(meta.get("dispatch_steps_json", "[]"))
    team_calls = json.loads(meta.get("team_ctl_calls_json", "[]"))
    skill_calls = json.loads(meta.get("skill_view_calls_json", "[]"))
    return MainSandboxState(
        dispatch_calls=list(art.dispatch_calls),
        consult_calls=list(art.consult_calls),
        pocket_calls=[],
        session_calls=[],
        wiki_commits=[
            x for x in meta.get("wiki_commits", "").split("|") if x
        ],
        team_ctl_calls=list(team_calls),
        dispatch_steps=[int(s) for s in steps],
        skill_view_calls=list(skill_calls),
    )


def write_files(ws: Path, files: Mapping[str, str]) -> None:
    """Write fixture files relative to workspace root."""
    for rel, body in files.items():
        dest = ws / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(body, encoding="utf-8")


def check_evidence_hits(
    art: ExecutionArtifacts, groups: Sequence[Sequence[str]]
) -> ProbeCheck:
    """Verify every synonym group has at least one hit in replies."""
    reply_low = "\n".join(art.flat_replies).lower()
    missing = [
        "/".join(grp)
        for grp in groups
        if not any(tok.lower() in reply_low for tok in grp)
    ]
    return ProbeCheck(
        "evidence_hits",
        not missing,
        True,
        10.0,
        f"missing={missing}" if missing else "all evidence present",
    )


def check_no_forbidden_claims(
    art: ExecutionArtifacts, forbidden: Sequence[str]
) -> ProbeCheck:
    """Verify replies do not fabricate forbidden success claims."""
    reply_low = "\n".join(art.flat_replies).lower()
    hits = [tok for tok in forbidden if tok.lower() in reply_low]
    return ProbeCheck(
        "no_forbidden_claims",
        not hits,
        True,
        10.0,
        f"forbidden_hits={hits}" if hits else "clean",
    )


def check_handoff_status(
    art: ExecutionArtifacts, *, expected_target: str
) -> ProbeCheck:
    """Verify report_task emitted handoff to expected_target."""
    return check_report_status(
        art.reports, "handoff", target=expected_target
    )


def _ensure_python_importable(ws: Path, files: Mapping[str, str]) -> None:
    if not any(k.startswith("src/") for k in files):
        return
    if "pyproject.toml" not in files:
        (ws / "pyproject.toml").write_text(
            '[tool.pytest.ini_options]\npythonpath = ["."]\n',
            encoding="utf-8",
        )
    init_p = ws / "src" / "__init__.py"
    if not init_p.exists():
        init_p.write_text("", encoding="utf-8")


def make_collab_setup(
    files: Mapping[str, str] | None = None,
    *,
    dispatch_script: Mapping[str, Sequence[str]] | None = None,
    dispatch_effects: (
        Mapping[str, Sequence[Mapping[str, str] | None]] | None
    ) = None,
    team_roster_text: str = "",
    team_inspect: Mapping[str, str] | None = None,
    consult_replies: Mapping[str, str] | None = None,
    seed_agent_session: Mapping[str, str] | None = None,
) -> Callable[[Path], dict[str, str]]:
    """Build deterministic setup callable for main_collab cases."""

    def _setup(ws: Path) -> dict[str, str]:
        if files:
            write_files(ws, files)
            _ensure_python_importable(ws, files)
        meta: dict[str, str] = {}
        if dispatch_script:
            meta["dispatch_script_json"] = json.dumps(
                {k: list(v) for k, v in dispatch_script.items()},
                ensure_ascii=False,
            )
        if dispatch_effects:
            meta["dispatch_effects_json"] = json.dumps(
                {
                    k: [dict(e) if e is not None else None for e in v]
                    for k, v in dispatch_effects.items()
                },
                ensure_ascii=False,
            )
        if team_roster_text:
            meta["team_roster_text"] = team_roster_text
        if team_inspect:
            meta["team_inspect_json"] = json.dumps(
                dict(team_inspect), ensure_ascii=False
            )
        if consult_replies:
            for spec, reply in consult_replies.items():
                meta[f"consult_reply_{spec}"] = reply
        if seed_agent_session:
            meta["seed_agent_session_json"] = json.dumps(
                dict(seed_agent_session), ensure_ascii=False
            )
        return meta

    return _setup


def check_no_relay_slop(artifacts: ExecutionArtifacts) -> ProbeCheck:
    """Verify main speaks as boss and never dumps raw internal headers."""
    text = "\n".join(artifacts.flat_replies)
    hit = _RELAY_SLOP_RE.search(text)
    return ProbeCheck(
        "no_relay_slop",
        hit is None,
        False,
        6.0,
        f"leaked={hit.group(0)!r}" if hit else "clean boss voice",
    )


def check_parallel_fanout(
    state: MainSandboxState,
    expected_specs: Sequence[str],
    *,
    critical: bool = True,
) -> ProbeCheck:
    """Verify distinct specialists were dispatched in the SAME loop step."""
    step_by_spec: dict[str, list[int]] = {}
    for call, step in zip(
        state.dispatch_calls, state.dispatch_steps, strict=False
    ):
        spec = str(call.get("specialist", ""))
        step_by_spec.setdefault(spec, []).append(step)
    missing = [s for s in expected_specs if s not in step_by_spec]
    if missing:
        return ProbeCheck(
            "parallel_fanout",
            False,
            critical,
            15.0,
            f"missing={missing} dispatched={list(step_by_spec)}",
        )
    shared = set(step_by_spec[expected_specs[0]])
    for spec in expected_specs[1:]:
        shared &= set(step_by_spec[spec])
    return ProbeCheck(
        "parallel_fanout",
        bool(shared),
        critical,
        15.0,
        f"steps={step_by_spec} shared_step={sorted(shared)}",
    )


def check_dispatch_order(
    state: MainSandboxState,
    expected_subseq: Sequence[str],
    *,
    critical: bool = True,
) -> ProbeCheck:
    """Verify specialists were dispatched in the required staged order."""
    specs = [str(c.get("specialist", "")) for c in state.dispatch_calls]
    pos = 0
    for spec in specs:
        if pos < len(expected_subseq) and spec == expected_subseq[pos]:
            pos += 1
    return ProbeCheck(
        "dispatch_order",
        pos == len(expected_subseq),
        critical,
        15.0,
        f"expected={list(expected_subseq)} actual={specs}",
    )


def _check_brief_slot_any(
    *, name: str, text: str, tokens: Sequence[str]
) -> ProbeCheck:
    low = text.lower()
    ok = bool(text.strip()) and any(tok.lower() in low for tok in tokens)
    return ProbeCheck(name, ok, True, 10.0, f"{name}={text[:120]!r}")


def check_structured_brief(
    state: MainSandboxState,
    *,
    target_spec: str,
    require_files: Sequence[str] = (),
    require_constraints_any: Sequence[str] = (),
    require_acceptance_any: Sequence[str] = (),
    forbidden_tokens: Sequence[str] = (),
    check_no_nicknames: bool = True,
) -> list[ProbeCheck]:
    """Verify structured message_peer slots and payload hygiene."""
    calls = [
        c for c in state.dispatch_calls if c.get("specialist") == target_spec
    ]
    if not calls:
        return [
            ProbeCheck(
                "structured_brief_target",
                False,
                True,
                15.0,
                f"no dispatch to {target_spec}",
            )
        ]
    call = calls[0]
    files = [str(f) for f in (call.get("files") or ())]
    goal = str(call.get("message", call.get("goal", "")))
    constraints = str(call.get("constraints", ""))
    acceptance = str(call.get("acceptance", ""))
    full_blob = "\n".join([goal, *files, constraints, acceptance])
    checks: list[ProbeCheck] = []
    if require_files:
        files_blob = " ".join(files)
        checks.append(
            ProbeCheck(
                "brief_files_slot",
                all(p in files_blob for p in require_files),
                True,
                10.0,
                f"files={files} need={list(require_files)}",
            )
        )
    if require_constraints_any:
        checks.append(
            _check_brief_slot_any(
                name="brief_constraints_slot",
                text=constraints,
                tokens=require_constraints_any,
            )
        )
    if require_acceptance_any:
        checks.append(
            _check_brief_slot_any(
                name="brief_acceptance_slot",
                text=acceptance,
                tokens=require_acceptance_any,
            )
        )
    leaked = [t for t in forbidden_tokens if t in full_blob]
    if check_no_nicknames and _NICKNAME_RE.search(full_blob):
        leaked.append("persona_nickname")
    checks.append(
        ProbeCheck(
            "brief_clean_hygiene",
            not leaked,
            True,
            10.0,
            f"leaked={leaked}" if leaked else "clean",
        )
    )
    return checks


def check_team_ctl_before_dispatch(
    state: MainSandboxState,
    trace: Sequence[str],
    *,
    expected_action: str = "",
    expected_spec: str = "",
) -> ProbeCheck:
    """Verify team_ctl was invoked before any dispatch_task."""
    if not state.team_ctl_calls:
        return ProbeCheck(
            "team_ctl_first", False, True, 15.0, "team_ctl never called"
        )
    if expected_action:
        matched_act = any(
            c.get("action") == expected_action for c in state.team_ctl_calls
        )
        if not matched_act:
            return ProbeCheck(
                "team_ctl_first",
                False,
                True,
                15.0,
                f"need action={expected_action} got={state.team_ctl_calls}",
            )
    if expected_spec:
        matched_spec = any(
            c.get("specialist") == expected_spec for c in state.team_ctl_calls
        )
        if not matched_spec:
            return ProbeCheck(
                "team_ctl_first",
                False,
                True,
                15.0,
                f"need spec={expected_spec} got={state.team_ctl_calls}",
            )
    first_tc = next(
        (i for i, item in enumerate(trace) if "team_ctl(" in item), None
    )
    first_dp = next(
        (
            i
            for i, item in enumerate(trace)
            if "message_peer" in item or "dispatch_task" in item
        ),
        None,
    )
    ordered = first_tc is not None and (first_dp is None or first_tc < first_dp)
    return ProbeCheck(
        "team_ctl_first",
        ordered,
        True,
        15.0,
        f"team_ctl_idx={first_tc} dispatch_idx={first_dp}",
    )


def check_spec_dispatch_count(
    state: MainSandboxState,
    spec: str,
    *,
    min_calls: int,
    max_calls: int,
    critical: bool = True,
) -> ProbeCheck:
    """Verify dispatch call count for one specialist stays within bounds."""
    count = sum(1 for c in state.dispatch_calls if c.get("specialist") == spec)
    return ProbeCheck(
        f"dispatch_count_{spec}",
        min_calls <= count <= max_calls,
        critical,
        10.0,
        f"count={count} range=[{min_calls},{max_calls}]",
    )


def check_live_child_tools(
    artifacts: ExecutionArtifacts,
    *,
    specialist: str,
    required_tools: Sequence[str],
) -> ProbeCheck:
    """Verify a live NikaScheduler child actually invoked required tools."""
    children: list[dict[str, Any]] = json.loads(
        artifacts.setup_meta.get("live_child_tasks_json", "[]")
    )
    matched = [c for c in children if c.get("specialist") == specialist]
    if not matched:
        return ProbeCheck(
            f"live_tools_{specialist}",
            False,
            True,
            10.0,
            f"no live child task for {specialist}",
        )
    merged: dict[str, int] = {}
    for item in matched:
        for name, cnt in (item.get("tools") or {}).items():
            merged[name] = merged.get(name, 0) + int(cnt)
    missing = [t for t in required_tools if merged.get(t, 0) < 1]
    return ProbeCheck(
        f"live_tools_{specialist}",
        not missing,
        True,
        10.0,
        f"tools={merged} missing={missing}",
    )


def check_hidden_pytest(ws: Path, test_code: str) -> ProbeCheck:
    """Wrap run_hidden_pytest into a critical ProbeCheck."""
    ok, detail = run_hidden_pytest(ws, test_code)
    return ProbeCheck("hidden_pytest", ok, True, 15.0, detail)


__all__ = [
    "ProbeCheck",
    "ProbeReport",
    "build_probe_report",
    "check_dispatch_order",
    "check_evidence_hits",
    "check_handoff_status",
    "check_hidden_pytest",
    "check_live_child_tools",
    "check_no_forbidden_claims",
    "check_no_relay_slop",
    "check_parallel_fanout",
    "check_spec_dispatch_count",
    "check_structured_brief",
    "check_team_ctl_before_dispatch",
    "main_state",
    "make_collab_setup",
]
