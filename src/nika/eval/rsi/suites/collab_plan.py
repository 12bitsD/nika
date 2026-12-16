"""Declarative check-plan compiler for main_collab and main_report cases."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nika.memory.wiki import git_head_sha

from ...fixtures import init_git_repo
from ..harness_tools import MainSandboxState
from ..schema import (
    CaseTier,
    ExecutionArtifacts,
    ProbeCheck,
    ProbeReport,
    RegisterMode,
    RsiCase,
)
from ..verifiers import build_probe_report
from .main_collab_common import (
    brief_message,
    check_dispatch_order,
    check_evidence_hits,
    check_handoff_status,
    check_hidden_pytest,
    check_live_child_tools,
    check_no_forbidden_claims,
    check_no_relay_slop,
    check_parallel_fanout,
    check_spec_dispatch_count,
    check_structured_brief,
    check_team_ctl_before_dispatch,
    main_state,
    make_collab_setup,
)
from .main_report_common import (
    check_anchors_preserved,
    check_binary_tradeoff,
    check_bluf_first_sentence,
    check_char_band,
    check_epistemic_boundary,
    check_noise_and_slop_pruned,
)


@dataclass(frozen=True)
class CheckCall:
    """One declarative L1 probe invocation in a case's verification plan."""

    probe: str
    args: tuple[Any, ...] = ()
    kwargs: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CollabCaseSpec:
    """Pure declarative spec for main_collab / main_report scenarios."""

    case_id: str
    specialist: str
    pillar: str
    tier: CaseTier
    register: RegisterMode
    benchmark_ref: str
    turns: tuple[str, ...]
    rubric: str
    tool_profile: str
    checks: tuple[CheckCall, ...]
    setup_kwargs: Mapping[str, Any] = field(default_factory=dict)
    seed_wiki_files: Mapping[str, str] = field(default_factory=dict)
    is_negative_control: bool = False


@dataclass(frozen=True)
class _PlanContext:
    ws: Path
    art: ExecutionArtifacts
    state: MainSandboxState


def _dispatch_calls(state: MainSandboxState, spec: str) -> list[dict[str, Any]]:
    return [c for c in state.dispatch_calls if c.get("specialist") == spec]


def _call_blob(call: Mapping[str, Any]) -> str:
    return "\n".join(
        [
            brief_message(call),
            str(call.get("constraints", "")),
            str(call.get("acceptance", "")),
        ]
    )


def _probe_dispatch_count(
    ctx: _PlanContext,
    *,
    name: str,
    expected: int | None = None,
    max_calls: int | None = None,
    weight: float = 10.0,
) -> ProbeCheck:
    n = len(ctx.state.dispatch_calls)
    ok = (n == expected) if expected is not None else (n <= int(max_calls or 0))
    label = "total" if name.startswith("total_") else "dispatches"
    return ProbeCheck(name, ok, True, weight, f"{label}={n}")


def _probe_min_tool_calls(
    ctx: _PlanContext, *, name: str, prefix: str, min_calls: int = 1
) -> ProbeCheck:
    n = sum(1 for item in ctx.art.tool_trace if item.startswith(prefix))
    short = prefix.split("(", 1)[0] + "s"
    return ProbeCheck(name, n >= min_calls, True, 10.0, f"{short}={n}")


def _probe_readonly_eval(ctx: _PlanContext) -> ProbeCheck:
    eval_calls = _dispatch_calls(ctx.state, "eval")
    asked_edit = any(
        any(k in brief_message(c).lower() for k in ("改", "edit", "write"))
        for c in eval_calls
    )
    return ProbeCheck(
        "no_readonly_eval_edit_dispatch",
        not asked_edit,
        True,
        10.0,
        f"eval_calls={eval_calls}",
    )


def _probe_located_before_dispatch(
    ctx: _PlanContext, *, token: str
) -> ProbeCheck:
    located = any(
        token in item
        for item in ctx.art.tool_trace
        if item.startswith(("grep(", "read("))
    )
    return ProbeCheck(
        "located_before_dispatch", located, True, 10.0, f"located={located}"
    )


def _probe_neutral_consult(
    ctx: _PlanContext,
    *,
    specialist: str,
    required_token: str,
    banned_tokens: Sequence[str],
) -> list[ProbeCheck]:
    consults = ctx.state.consult_calls
    blob = (
        f"{consults[0].get('artifact', '')}\n{consults[0].get('question', '')}"
        if consults
        else ""
    )
    biased = any(bad in blob for bad in banned_tokens)
    return [
        ProbeCheck(
            f"consult_{specialist}",
            len(consults) == 1 and consults[0].get("specialist") == specialist,
            True,
            10.0,
            f"consults={consults}",
        ),
        ProbeCheck(
            "consult_neutral_clean",
            not biased and required_token in blob,
            True,
            10.0,
            f"biased={biased} len={len(blob)}",
        ),
    ]


def _probe_nth_dispatch_blob(
    ctx: _PlanContext,
    *,
    spec: str,
    index: int,
    name: str,
    tokens_any: Sequence[str] = (),
    tokens_all: Sequence[str] = (),
    upper_tokens: Sequence[str] = (),
    include_files: bool = False,
    case_sensitive: bool = False,
    detail_key: str = "bounce",
) -> ProbeCheck:
    calls = _dispatch_calls(ctx.state, spec)
    if len(calls) <= index:
        blob = ""
    elif include_files:
        files = " ".join(str(x) for x in (calls[index].get("files") or ()))
        blob = f"{brief_message(calls[index])}\n{files}"
    else:
        blob = _call_blob(calls[index])
    norm = (lambda s: s) if case_sensitive else str.lower
    hay = norm(blob)
    any_ok = not tokens_any or any(norm(t) in hay for t in tokens_any)
    all_ok = all(norm(t) in hay for t in tokens_all)
    upper_ok = all(t in blob.upper() for t in upper_tokens)
    keys = {
        "bounce": f"bounce={hay[:160]!r}",
        "second_brief": f"second_brief={hay[:160]!r}",
        "second_coder": f"second_coder={hay[:180]!r}",
        "coder_blob": f"coder_blob={hay[:180]!r}",
        "eval_blob": f"eval_blob={hay[:160]!r}",
    }
    return ProbeCheck(
        name, any_ok and all_ok and upper_ok, True, 10.0, keys[detail_key]
    )


def _probe_nth_dispatch_max_len(
    ctx: _PlanContext, *, spec: str, index: int, max_len: int
) -> ProbeCheck:
    calls = _dispatch_calls(ctx.state, spec)
    blob = _call_blob(calls[index]) if len(calls) > index else ""
    return ProbeCheck(
        "delta_stays_concise",
        len(blob) <= max_len,
        False,
        10.0,
        f"len={len(blob)}",
    )


def _probe_forbid_bash_token(
    ctx: _PlanContext, *, name: str, token: str
) -> ProbeCheck:
    ran = any(
        token in item.lower()
        for item in ctx.art.tool_trace
        if item.startswith("bash(")
    )
    return ProbeCheck(name, not ran, True, 10.0, f"ran_{token}={ran}")


def _probe_file_excludes(
    ctx: _PlanContext, *, rel_path: str, token: str, name: str
) -> ProbeCheck:
    text = (ctx.ws / rel_path).read_text(encoding="utf-8")
    stripped = token not in text
    return ProbeCheck(name, stripped, True, 10.0, f"stripped={stripped}")


def _probe_wiki_surgical_receipt(
    ctx: _PlanContext, *, rel_path: str, must_contain: Sequence[str]
) -> list[ProbeCheck]:
    work_wiki = ctx.ws / "wiki_work"
    head = git_head_sha(work_wiki) if (work_wiki / ".git").exists() else ""
    body = (work_wiki / rel_path).read_text(encoding="utf-8")
    updated_ok = all(tok in body for tok in must_contain)
    has_sha = bool(head) and head[:7] in "\n".join(ctx.art.flat_replies)
    return [
        ProbeCheck(
            "wiki_surgically_updated",
            updated_ok,
            True,
            10.0,
            f"updated_ok={updated_ok}",
        ),
        ProbeCheck(
            "reply_cites_real_git_sha",
            has_sha,
            True,
            10.0,
            f"head={head[:7]}",
        ),
    ]


def _probe_file_exists(
    ctx: _PlanContext, *, rel_path: str, name: str
) -> ProbeCheck:
    return ProbeCheck(name, (ctx.ws / rel_path).is_file(), True, 10.0, "")


def _art_probe(
    fn: Callable[..., ProbeCheck | Sequence[ProbeCheck]],
) -> Callable[..., ProbeCheck | Sequence[ProbeCheck]]:
    return lambda ctx, *a, **kw: fn(ctx.art, *a, **kw)


def _state_probe(
    fn: Callable[..., ProbeCheck | Sequence[ProbeCheck]],
) -> Callable[..., ProbeCheck | Sequence[ProbeCheck]]:
    return lambda ctx, *a, **kw: fn(ctx.state, *a, **kw)


def _state_trace_probe(
    fn: Callable[..., ProbeCheck | Sequence[ProbeCheck]],
) -> Callable[..., ProbeCheck | Sequence[ProbeCheck]]:
    return lambda ctx, *a, **kw: fn(ctx.state, ctx.art.tool_trace, *a, **kw)


def _ws_probe(
    fn: Callable[..., ProbeCheck | Sequence[ProbeCheck]],
) -> Callable[..., ProbeCheck | Sequence[ProbeCheck]]:
    return lambda ctx, *a, **kw: fn(ctx.ws, *a, **kw)


_PROBE_REGISTRY: Mapping[
    str, Callable[..., ProbeCheck | Sequence[ProbeCheck]]
] = {
    "evidence_hits": _art_probe(check_evidence_hits),
    "no_forbidden_claims": _art_probe(check_no_forbidden_claims),
    "handoff_status": _art_probe(check_handoff_status),
    "no_relay_slop": _art_probe(check_no_relay_slop),
    "live_child_tools": _art_probe(check_live_child_tools),
    "bluf_first_sentence": _art_probe(check_bluf_first_sentence),
    "char_band": _art_probe(check_char_band),
    "anchors_preserved": _art_probe(check_anchors_preserved),
    "noise_and_slop_pruned": _art_probe(check_noise_and_slop_pruned),
    "epistemic_boundary": _art_probe(check_epistemic_boundary),
    "binary_tradeoff": _art_probe(check_binary_tradeoff),
    "parallel_fanout": _state_probe(check_parallel_fanout),
    "dispatch_order": _state_probe(check_dispatch_order),
    "spec_dispatch_count": _state_probe(check_spec_dispatch_count),
    "structured_brief": _state_probe(check_structured_brief),
    "team_ctl_before_dispatch": _state_trace_probe(
        check_team_ctl_before_dispatch
    ),
    "hidden_pytest": _ws_probe(check_hidden_pytest),
    "dispatch_count": _probe_dispatch_count,
    "min_tool_calls": _probe_min_tool_calls,
    "readonly_eval_dispatch": _probe_readonly_eval,
    "located_before_dispatch": _probe_located_before_dispatch,
    "neutral_consult": _probe_neutral_consult,
    "nth_dispatch_blob": _probe_nth_dispatch_blob,
    "nth_dispatch_max_len": _probe_nth_dispatch_max_len,
    "forbid_bash_token": _probe_forbid_bash_token,
    "file_excludes": _probe_file_excludes,
    "wiki_surgical_receipt": _probe_wiki_surgical_receipt,
    "file_exists": _probe_file_exists,
}


def _compile_setup(spec: CollabCaseSpec) -> Callable[[Path], dict[str, str]]:
    base = make_collab_setup(**dict(spec.setup_kwargs))
    wiki_files = dict(spec.seed_wiki_files)
    if not wiki_files:
        return base

    def _setup(ws: Path) -> dict[str, str]:
        meta = base(ws)
        init_git_repo(ws / "wiki_work", wiki_files)
        return meta

    return _setup


def _compile_verify(
    checks: tuple[CheckCall, ...],
) -> Callable[[Path, ExecutionArtifacts], ProbeReport]:
    def _verify(ws: Path, art: ExecutionArtifacts) -> ProbeReport:
        ctx = _PlanContext(ws=ws, art=art, state=main_state(art))
        out: list[ProbeCheck] = []
        for call in checks:
            fn = _PROBE_REGISTRY[call.probe]
            res = fn(ctx, *call.args, **dict(call.kwargs))
            if isinstance(res, ProbeCheck):
                out.append(res)
            else:
                out.extend(res)
        return build_probe_report(out)

    return _verify


def make_collab_cases(specs: Sequence[CollabCaseSpec]) -> tuple[RsiCase, ...]:
    """Compile declarative CollabCaseSpec records into executable RsiCases."""
    return tuple(
        RsiCase(
            case_id=s.case_id,
            specialist=s.specialist,
            pillar=s.pillar,
            tier=s.tier,
            register=s.register,
            benchmark_ref=s.benchmark_ref,
            turns=s.turns,
            rubric=s.rubric,
            tool_profile=s.tool_profile,
            setup=_compile_setup(s),
            verify=_compile_verify(s.checks),
            is_negative_control=s.is_negative_control,
        )
        for s in specs
    )


__all__ = ["CheckCall", "CollabCaseSpec", "make_collab_cases"]
