"""Real isolated RSI A/B evaluation for Skill proposals.

Runs baseline (current skills) vs candidate (isolated draft skill) arms on real
``RsiCase`` scenarios via ``execute_rsi_case`` in temporary workspaces, scores
them with deterministic L1 probes + L2 craft judge + L3a register density, and
runs a position-swapped blind pairwise duel between the two arms. Never executes
commands from the proposal itself outside the sandboxed RSI case harness, and
never touches installed user skills.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .eval.rsi.judges import duel_pairwise
from .eval.rsi.runner import _resolve_prompts, _run_one_trial
from .eval.rsi.schema import RsiCase
from .eval.rsi.suites.coder import select_cases as _select_rsi_cases
from .memory_store import atomic_write_text
from .skill_install import _split_skill_body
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


def _candidate_prompt(
    base_prompt: str, skill_name: str, draft_skill_md: str
) -> str:
    desc = next(
        (
            ln.split(":", 1)[1].strip()
            for ln in draft_skill_md.splitlines()[:20]
            if ln.startswith("description:")
        ),
        skill_name,
    )
    body = _split_skill_body(draft_skill_md)
    return (
        f"{base_prompt}\n\nAvailable Skills:\n- {skill_name}: {desc}\n\n"
        f"# Skill: {skill_name}\n{body}\n"
    )


def _reply_text(trial: dict[str, Any]) -> str:
    snap = str(trial.get("written_doc_snapshot") or "").strip()
    if snap:
        return snap
    return "\n\n".join(str(x) for x in trial.get("flat_replies") or [])


def _arm_points_90(trial: dict[str, Any]) -> float:
    return round(
        float(trial["l1_points_45"])
        + float(trial["l2_points_35"])
        + float(trial["l3a_points_10"]),
        1,
    )


def _slim_trial(trial: dict[str, Any]) -> dict[str, Any]:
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
    )
    out = {k: trial.get(k) for k in keys}
    out["points_90"] = _arm_points_90(trial)
    return out


async def _evaluate_pair(
    case: RsiCase,
    provider: Any,
    judge: Any,
    *,
    base_prompt: str,
    cand_prompt: str,
    repo_root: Path,
    base_skills: Path,
    cand_skills: Path,
) -> dict[str, Any]:
    base_trial = await _run_one_trial(
        case,
        provider,
        base_prompt,
        short_circuit=False,
        ref_reply=None,
        repo_root=repo_root,
        judge_provider=judge,
        skills_dir=base_skills,
    )
    cand_trial = await _run_one_trial(
        case,
        provider,
        cand_prompt,
        short_circuit=False,
        ref_reply=None,
        repo_root=repo_root,
        judge_provider=judge,
        skills_dir=cand_skills,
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
        "baseline_score": round(b_pts * 100.0 / 90.0, 1),
        "candidate_score": round(c_pts * 100.0 / 90.0, 1),
        "delta": round((c_pts - b_pts) * 100.0 / 90.0, 1),
        "duel": duel,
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
    cases = select_proposal_cases(
        repo_root, specialist=role, tier=tier, only=only, max_cases=max_cases
    )
    if not cases:
        raise ValueError(
            f"未找到匹配的 RSI 用例：specialist={role} tier={tier}"
        )
    prompts = _resolve_prompts(repo_root, "specialist")
    base_prompt = prompts.get(role) or prompts["main"]
    cand_prompt = _candidate_prompt(base_prompt, skill_name, draft)
    judge = judge_provider or provider
    eval_id = f"eval_{uuid.uuid4().hex[:10]}"
    out_dir = (
        Path(memory_dir) / "proposals" / "rsi_runs" / proposal_id / eval_id
    )
    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix=f"skill-rsi-{proposal_id}-") as td:
        base_skills, cand_skills = _build_arm_skill_dirs(
            Path(td),
            repo_root=repo_root,
            home_dir=home_dir,
            skill_name=skill_name,
            draft_skill_md=draft,
        )
        for case in cases:
            pair = await _evaluate_pair(
                case,
                provider,
                judge,
                base_prompt=base_prompt,
                cand_prompt=cand_prompt,
                repo_root=repo_root,
                base_skills=base_skills,
                cand_skills=cand_skills,
            )
            results.append(pair)
            atomic_write_text(
                out_dir
                / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', case.case_id)}.json",
                json.dumps(pair, ensure_ascii=False, indent=2) + "\n",
            )
    n = len(results)
    b_mean = round(sum(r["baseline_score"] for r in results) / n, 1)
    c_mean = round(sum(r["candidate_score"] for r in results) / n, 1)
    summary = {
        "eval_id": eval_id,
        "proposal_id": proposal_id,
        "skill_name": skill_name,
        "specialist": role,
        "tier": tier,
        "draft_sha256": draft_sha,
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
        "report_dir": str(out_dir),
        "completed_at": utc_now_iso(),
    }
    atomic_write_text(
        out_dir / "summary.json",
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
    )
    _attach_evaluation(memory_dir, proposal_id, summary)
    return summary


def _attach_evaluation(
    memory_dir: Path, proposal_id: str, summary: dict[str, Any]
) -> None:
    items, idx = _mutate_raw(memory_dir, proposal_id)
    rec = items[idx]
    if rec.get("draft_sha256") == summary["draft_sha256"]:
        rec["evaluation"] = summary
    else:
        rec["stale_evaluation"] = summary
    _write_raw_items(memory_dir, items)
