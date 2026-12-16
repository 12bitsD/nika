"""Real isolated RSI A/B evaluation for Skill proposals.

Runs baseline (current skills) vs candidate (isolated draft skill) arms on real
``RsiCase`` scenarios via ``execute_rsi_case`` in temporary workspaces. Each arm
resolves ``skill_view`` strictly through the role's pack allowlist plus enabled
user skills (and, in the candidate arm only, the candidate skill for its target
role), records whether the skill was advertised in ``Available Skills:`` and
actually loaded via ``skill_view``, and scores with real L1/L2/L3a + blind duel.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from nextloop import SkillRegistry

from nika.contracts import ALL_DECLARED_TOOLS
from nika.eval.rsi.harness import pack_role_for_specialist
from nika.eval.rsi.judges import duel_pairwise
from nika.eval.rsi.runner import _resolve_prompts, _run_one_trial
from nika.eval.rsi.schema import RsiCase
from nika.eval.rsi.suites.coder import select_cases as _select_rsi_cases
from nika.memory.memory_store import atomic_write_text
from nika.workspace.rsi_sandbox import SandboxProfile, resolve_proposal_sandbox

from .packs import load_specialist_packs
from .skill_admin import SkillConfigStore
from .skill_proposals import (
    _mutate_raw,
    _write_raw_items,
    get_proposal,
    utc_now_iso,
)


def _link_skill_tree(src: Path, dst: Path, skip: str = "") -> None:
    dst.mkdir(parents=True, exist_ok=True)
    if not src.is_dir():
        return
    for child in sorted(src.iterdir()):
        if child.name.startswith(".") or child.name == skip:
            continue
        if (child / "SKILL.md").is_file() and not child.is_symlink():
            os.symlink(
                child.resolve(), dst / child.name, target_is_directory=True
            )


def _build_arm_skill_dirs(
    base_td: Path,
    *,
    repo_root: Path,
    home_dir: Path | None,
    skill_name: str,
    draft_skill_md: str,
) -> tuple[Path, Path]:
    base_skills = base_td / "baseline_skills"
    cand_skills = base_td / "candidate_skills"
    _link_skill_tree(repo_root / "skills", base_skills, skip=skill_name)
    _link_skill_tree(repo_root / "skills", cand_skills, skip=skill_name)
    if home_dir is not None:
        _link_skill_tree(home_dir / "skills", base_skills, skip=skill_name)
        _link_skill_tree(home_dir / "skills", cand_skills, skip=skill_name)
    if (repo_root / "skills" / skill_name / "SKILL.md").is_file():
        os.symlink(
            (repo_root / "skills" / skill_name).resolve(),
            base_skills / skill_name,
            target_is_directory=True,
        )
    if (
        home_dir is not None
        and (home_dir / "skills" / skill_name / "SKILL.md").is_file()
    ):
        os.symlink(
            (home_dir / "skills" / skill_name).resolve(),
            base_skills / skill_name,
            target_is_directory=True,
        )
    cand_dir = cand_skills / skill_name
    cand_dir.mkdir(parents=True, exist_ok=True)
    (cand_dir / "SKILL.md").write_text(draft_skill_md, encoding="utf-8")
    return base_skills, cand_skills


def _user_enabled_skills(home_dir: Path | None, role: str) -> set[str]:
    if home_dir is None or not (home_dir / "skills").is_dir():
        return set()
    configs, _err = SkillConfigStore(home_dir / "skills.toml").read_lenient()
    out: set[str] = set()
    for child in (home_dir / "skills").iterdir():
        delta = configs.get(child.name)
        if delta is None or role not in delta.enabled or role in delta.disabled:
            continue
        if (child / "SKILL.md").is_file() and not child.is_symlink():
            out.add(child.name)
    return out


def _pack_skills(repo_root: Path) -> dict[str, tuple[str, ...]]:
    packs = load_specialist_packs(
        repo_root / "specialists",
        available_tools=ALL_DECLARED_TOOLS,
        shared_skills_dir=repo_root / "skills",
    )
    return {str(k): tuple(p.skills) for k, p in packs.items()}


def _strip_skills_block(prompt: str) -> str:
    if "\n\nAvailable Skills:\n" in prompt:
        return prompt.split("\n\nAvailable Skills:\n", 1)[0]
    return prompt


def _render_arm_prompt(
    base_prompt: str, skills_dir: Path, allowed: Sequence[str]
) -> str:
    dirs = [
        skills_dir / name
        for name in sorted(set(allowed))
        if (skills_dir / name / "SKILL.md").is_file()
    ]
    if not dirs:
        return base_prompt
    from .catalog import render_compact_skills_block

    specs = SkillRegistry(dirs).list()
    block = render_compact_skills_block(specs, budget_chars=0).strip()
    return f"{base_prompt}\n\n{block}" if block else base_prompt


def _reply_text(trial: Mapping[str, Any]) -> str:
    snap = str(trial.get("written_doc_snapshot") or "").strip()
    if snap:
        return snap
    return "\n\n".join(str(x) for x in trial.get("flat_replies") or [])


def _arm_points_90(trial: Mapping[str, Any]) -> float:
    return round(
        float(trial["l1_points_45"])
        + float(trial["l2_points_35"])
        + float(trial["l3a_points_10"]),
        1,
    )


def _slim_trial(trial: Mapping[str, Any]) -> dict[str, Any]:
    keys = (
        "passed",
        "score_100",
        "l1_hard_gate",
        "l1_points_45",
        "l1_summary",
        "l2_points_35",
        "l2_bottleneck_5",
        "l2_note",
        "l3a_points_10",
        "l3a_clean",
        "tool_trace",
        "flat_replies",
        "telemetry",
        "skill_view_calls",
        "skill_view_denied",
        "skill_advertised",
        "skill_allowed",
    )
    out = {k: trial.get(k) for k in keys}
    out["points_90"] = _arm_points_90(trial)
    return out


def _trigger_observability(
    skill_name: str,
    base_trial: Mapping[str, Any],
    cand_trial: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "advertised": skill_name in (cand_trial.get("skill_advertised") or []),
        "candidate_skill_view_called": skill_name
        in (cand_trial.get("skill_view_calls") or []),
        "baseline_skill_view_called": skill_name
        in (base_trial.get("skill_view_calls") or []),
        "candidate_skill_view_denied": cand_trial.get("skill_view_denied")
        or [],
        "baseline_skill_view_denied": base_trial.get("skill_view_denied") or [],
    }


async def _evaluate_pair(
    case: RsiCase,
    provider: Any,
    judge: Any,
    *,
    skill_name: str,
    target_role: str,
    base_prompt: str,
    repo_root: Path,
    home_dir: Path | None,
    pack_skills: Mapping[str, tuple[str, ...]],
    base_skills: Path,
    cand_skills: Path,
    sandbox: SandboxProfile,
) -> dict[str, Any]:
    case_role = pack_role_for_specialist(case.specialist)
    base_allowed = set(pack_skills.get(case_role, ())) | _user_enabled_skills(
        home_dir, case_role
    )
    cand_allowed = set(base_allowed)
    if case_role == target_role:
        cand_allowed.add(skill_name)
    base_trial = await _run_one_trial(
        case,
        provider,
        _render_arm_prompt(base_prompt, base_skills, sorted(base_allowed)),
        short_circuit=False,
        ref_reply=None,
        repo_root=repo_root,
        judge_provider=judge,
        skills_dir=base_skills,
        allowed_skills=sorted(base_allowed),
        sandbox=sandbox,
    )
    cand_trial = await _run_one_trial(
        case,
        provider,
        _render_arm_prompt(base_prompt, cand_skills, sorted(cand_allowed)),
        short_circuit=False,
        ref_reply=None,
        repo_root=repo_root,
        judge_provider=judge,
        skills_dir=cand_skills,
        allowed_skills=sorted(cand_allowed),
        sandbox=sandbox,
    )
    cand_text = _reply_text(cand_trial)
    base_text = _reply_text(base_trial)
    duel = None
    if cand_text.strip() or base_text.strip():
        duel_v = await duel_pairwise(
            judge, case, cand_text=cand_text, ref_text=base_text
        )
        duel = {
            "points_10": duel_v.points_10,
            "ab_winner": duel_v.ab_winner,
            "ba_winner": duel_v.ba_winner,
            "reason": duel_v.reason,
        }
    b_pts = _arm_points_90(base_trial)
    c_pts = _arm_points_90(cand_trial)
    return {
        "case_id": case.case_id,
        "pillar": case.pillar,
        "case_role": case_role,
        "baseline_score": round(b_pts * 100.0 / 90.0, 1),
        "candidate_score": round(c_pts * 100.0 / 90.0, 1),
        "delta": round((c_pts - b_pts) * 100.0 / 90.0, 1),
        "duel": duel,
        "trigger_observability": _trigger_observability(
            skill_name, base_trial, cand_trial
        ),
        "baseline": _slim_trial(base_trial),
        "candidate": _slim_trial(cand_trial),
    }


def select_proposal_cases(
    repo_root: Path,
    *,
    specialist: str,
    tier: str = "canary",
    only: Sequence[str] = (),
    max_cases: int = 2,
) -> list[RsiCase]:
    del repo_root
    cases = _select_rsi_cases(specialist, tier, tuple(only))
    filtered = [
        c
        for c in cases
        if c.tool_profile not in ("peer_comm_live", "main_live_sched")
    ]
    return filtered[: max(1, max_cases)]


async def run_proposal_rsi_ab(
    memory_dir: Path,
    proposal_id: str,
    *,
    provider: Any,
    repo_root: Path,
    judge_provider: Any | None = None,
    home_dir: Path | None = None,
    specialist: str | None = None,
    tier: str = "canary",
    only: Sequence[str] = (),
    max_cases: int = 2,
    cases: Sequence[RsiCase] | None = None,
) -> dict[str, Any]:
    """Run real isolated RSI A/B and persist the draft-bound evaluation."""
    rec = get_proposal(
        memory_dir, proposal_id, repo_root=repo_root, home_dir=home_dir
    )
    if rec["route"] != "procedure" or not rec["draft_skill_md"]:
        raise ValueError("仅具备有效 SKILL.md 草稿的步骤类提案可运行 RSI 评测")
    draft = rec["draft_skill_md"]
    draft_sha = rec["draft_sha256"]
    skill_name = rec["skill_name"]
    role = str(specialist or rec["role"] or "main")
    selected = (
        list(cases)
        if cases is not None
        else select_proposal_cases(
            repo_root,
            specialist=role,
            tier=tier,
            only=only,
            max_cases=max_cases,
        )
    )
    if not selected:
        raise ValueError(
            f"未找到匹配的 RSI 用例：specialist={role} tier={tier}"
        )
    prompts = _resolve_prompts(repo_root, "specialist")
    base_prompt = _strip_skills_block(prompts.get(role) or prompts["main"])
    pack_skills = _pack_skills(repo_root)
    judge = judge_provider or provider
    eval_id = f"eval_{uuid.uuid4().hex[:10]}"
    out_dir = (
        Path(memory_dir) / "proposals" / "rsi_runs" / proposal_id / eval_id
    )
    results: list[dict[str, Any]] = []
    sandbox = resolve_proposal_sandbox()
    with tempfile.TemporaryDirectory(prefix=f"skill-rsi-{proposal_id}-") as td:
        base_skills, cand_skills = _build_arm_skill_dirs(
            Path(td),
            repo_root=repo_root,
            home_dir=home_dir,
            skill_name=skill_name,
            draft_skill_md=draft,
        )
        for case in selected:
            pair = await _evaluate_pair(
                case,
                provider,
                judge,
                skill_name=skill_name,
                target_role=role,
                base_prompt=base_prompt,
                repo_root=repo_root,
                home_dir=home_dir,
                pack_skills=pack_skills,
                base_skills=base_skills,
                cand_skills=cand_skills,
                sandbox=sandbox,
            )
            results.append(pair)
            atomic_write_text(
                out_dir
                / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', case.case_id)}.json",
                json.dumps(pair, ensure_ascii=False, indent=2) + "\n",
            )
    summary = _summarize_results(
        results,
        eval_id=eval_id,
        proposal_id=proposal_id,
        skill_name=skill_name,
        role=role,
        tier=tier,
        draft_sha=draft_sha,
        out_dir=out_dir,
        sandbox=sandbox,
    )
    atomic_write_text(
        out_dir / "summary.json",
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
    )
    atomic_write_text(
        out_dir / "trigger_observability.json",
        json.dumps(
            summary["trigger_observability"], ensure_ascii=False, indent=2
        )
        + "\n",
    )
    _attach_evaluation(memory_dir, proposal_id, summary)
    return summary


def _summarize_results(
    results: Sequence[Mapping[str, Any]],
    *,
    eval_id: str,
    proposal_id: str,
    skill_name: str,
    role: str,
    tier: str,
    draft_sha: str,
    out_dir: Path,
    sandbox: SandboxProfile,
) -> dict[str, Any]:
    n = len(results)
    b_mean = round(sum(float(r["baseline_score"]) for r in results) / n, 1)
    c_mean = round(sum(float(r["candidate_score"]) for r in results) / n, 1)
    return {
        "eval_id": eval_id,
        "proposal_id": proposal_id,
        "skill_name": skill_name,
        "specialist": role,
        "tier": tier,
        "draft_sha256": draft_sha,
        "isolation": {
            "mode": sandbox.mode,
            "disabled_tools": list(sandbox.disabled_tools),
            "detail": sandbox.detail,
        },
        "status": "completed",
        "case_count": n,
        "baseline_score": b_mean,
        "candidate_score": c_mean,
        "delta": round(c_mean - b_mean, 1),
        "hard_gate_all": all(r["candidate"]["l1_hard_gate"] for r in results),
        "baseline_hard_gate_all": all(
            r["baseline"]["l1_hard_gate"] for r in results
        ),
        "duel_wins": sum(
            1 for r in results if r["duel"] and r["duel"]["points_10"] > 5
        ),
        "cases": [
            {
                "case_id": r["case_id"],
                "baseline_score": r["baseline_score"],
                "candidate_score": r["candidate_score"],
                "delta": r["delta"],
                "candidate_hard_gate": r["candidate"]["l1_hard_gate"],
                "duel": r["duel"],
            }
            for r in results
        ],
        "trigger_observability": {
            str(r["case_id"]): r["trigger_observability"] for r in results
        },
        "report_dir": str(out_dir),
        "completed_at": utc_now_iso(),
    }


def _attach_evaluation(
    memory_dir: Path, proposal_id: str, summary: dict[str, Any]
) -> None:
    items, idx = _mutate_raw(memory_dir, proposal_id)
    rec = items[idx]
    if "base_skill_sha256" not in rec:
        rec["base_skill_sha256"] = summary.get("base_skill_sha256", "")
        rec["base_skill_origin"] = summary.get("base_skill_origin", "")
    if rec.get("draft_sha256") == summary["draft_sha256"]:
        rec["evaluation"] = summary
    else:
        rec["stale_evaluation"] = summary
    _write_raw_items(memory_dir, items)
