"""Tiered RSI benchmark runner with caching, Pass^k, and Lift comparison."""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import httpx
from nextloop import ModelProvider, OpenAIProvider

from nika.config import DEFAULT_EVAL_MAX_TOKENS
from nika.contracts import ALL_DECLARED_TOOLS
from nika.skills.packs import load_specialist_packs
from nika.workspace.rsi_sandbox import SandboxProfile

from ..runner import LiveProviderSettings, load_provider_settings
from .harness import (
    RetryingProvider,
    execute_rsi_case,
    pack_role_for_specialist,
)
from .judges import (
    duel_pairwise,
    judge_craft,
    score_register_density,
)
from .schema import CraftVerdict, DuelVerdict, RsiCase
from .suites.coder import select_cases

PASS_SCORE_THRESHOLD = 75.0
MIN_CRAFT_BOTTLENECK = 3.5


@dataclass(frozen=True)
class RunSpec:
    """Configuration for one RSI evaluation run."""

    repo_root: Path
    specialist: str
    tier: str
    only: tuple[str, ...]
    baseline: str
    pass_k: int
    short_circuit_judge: bool
    concurrency: int
    tag: str
    resume_dir: str
    compare_dir: str


def _resolve_prompts(
    repo_root: Path, baseline: str
) -> dict[str, str]:
    packs = load_specialist_packs(
        repo_root / "specialists",
        available_tools=ALL_DECLARED_TOOLS,
        shared_skills_dir=repo_root / "skills",
    )
    aliases = (
        "main_collab",
        "main_report",
        "doc_write",
        "peer_comm",
        "peer_comm_hard",
        "real_repo_bench",
        "cloud_trace",
    )
    if baseline == "generic":
        sys_only = (
            (repo_root / "specialists" / "SYSTEM.md")
            .read_text(encoding="utf-8")
            .strip()
        )
        prompts = {str(k): sys_only for k in packs}
        for alias in aliases:
            prompts[alias] = sys_only
        return prompts
    prompts = {}
    for key, pack in packs.items():
        prompt = pack.loop_config.system_prompt
        if pack.skill_registry is not None:
            from nika.skills.catalog import render_compact_skills_block

            block = render_compact_skills_block(
                pack.skill_registry.list(), budget_chars=0
            ).strip()
            if block:
                prompt = f"{prompt}\n\n{block}"
        prompts[str(key)] = prompt
    for alias in aliases:
        role = pack_role_for_specialist(alias)
        if role in prompts:
            prompts[alias] = prompts[role]
    return prompts


def _load_cached(out_dir: Path, case_id: str) -> dict[str, Any] | None:
    path = out_dir / f"{case_id}.json"
    if not path.is_file():
        return None
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    trials = data.get("trials") or []
    if any(
        t.get("l2_note") == "judge_craft timed out"
        or t.get("l3a_note") == "empty assistant response"
        for t in trials
    ):
        return None
    return data


def _load_compare_reply(compare_dir: Path | None, case_id: str) -> str | None:
    if compare_dir is None:
        return None
    path = compare_dir / f"{case_id}.json"
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    trials = data.get("trials") or []
    if not trials:
        return None
    snap = str(trials[0].get("written_doc_snapshot") or "").strip()
    if snap:
        return snap
    replies = trials[0].get("flat_replies") or []
    return "\n\n".join(str(x) for x in replies)


async def _score_craft_safe(
    provider: ModelProvider,
    case: RsiCase,
    artifacts: Any,
    probe: Any,
    *,
    short_circuit: bool,
) -> CraftVerdict:
    if short_circuit and not probe.hard_gate_passed:
        return CraftVerdict({}, 0.0, 0.0, "short-circuited on L1 fail")
    try:
        return await asyncio.wait_for(
            judge_craft(provider, case, artifacts, probe), timeout=260.0
        )
    except TimeoutError:
        return CraftVerdict({}, 0.0, 0.0, "judge_craft timed out")


async def _score_duel_safe(
    provider: ModelProvider,
    case: RsiCase,
    cand_text: str,
    ref_reply: str | None,
) -> tuple[DuelVerdict | None, float, float]:
    if ref_reply is None:
        return None, 0.0, 90.0
    try:
        duel_v = await asyncio.wait_for(
            duel_pairwise(
                provider, case, cand_text=cand_text, ref_text=ref_reply
            ),
            timeout=260.0,
        )
    except TimeoutError:
        duel_v = DuelVerdict(5.0, "tie", "tie", "duel timed out")
    return duel_v, duel_v.points_10, 100.0


def _split_register_replies(artifacts: Any) -> tuple[tuple[str, ...], ...]:
    raw = artifacts.setup_meta.get("comm_all_turns_json", "")
    if not raw:
        return artifacts.flat_replies, ()
    turns = json.loads(raw)
    user_replies = tuple(
        t["reply"]
        for t in turns
        if t["sender"] != "agent" and t["reply"].strip()
    )
    agent_replies = tuple(
        t["reply"]
        for t in turns
        if t["sender"] == "agent" and t["reply"].strip()
    )
    return user_replies or artifacts.flat_replies, agent_replies


class _UsageTrackingProvider:
    """Transparent observer recording call counts and token usage (if any).

    Only exposes ``complete_with_preview`` when the wrapped provider actually
    supports streaming previews, so non-streaming providers are not misreported.
    """

    complete_with_preview: Any = None

    def __init__(self, inner: ModelProvider) -> None:
        self._inner = inner
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.has_usage = False
        if callable(getattr(inner, "complete_with_preview", None)):
            self.complete_with_preview = self._complete_with_preview

    def _record(self, resp: Any) -> None:
        self.calls += 1
        usage = getattr(resp, "usage", None)
        if usage is not None:
            in_tok = getattr(usage, "input_tokens", None)
            out_tok = getattr(usage, "output_tokens", None)
            if in_tok is not None or out_tok is not None:
                self.has_usage = True
                self.input_tokens += int(in_tok or 0)
                self.output_tokens += int(out_tok or 0)

    async def complete(
        self, request: Any, *, attempt: int, cancel: asyncio.Event
    ) -> Any:
        resp = await self._inner.complete(
            request, attempt=attempt, cancel=cancel
        )
        self._record(resp)
        return resp

    async def _complete_with_preview(
        self, request: Any, *, attempt: int, cancel: asyncio.Event, emit: Any
    ) -> Any:
        preview = cast(Any, self._inner).complete_with_preview
        resp = await preview(request, attempt=attempt, cancel=cancel, emit=emit)
        self._record(resp)
        return resp

    def summary(self) -> dict[str, Any]:
        return {
            "model_calls": self.calls,
            "input_tokens": self.input_tokens if self.has_usage else "未采集",
            "output_tokens": self.output_tokens if self.has_usage else "未采集",
        }


async def _run_one_trial(
    case: RsiCase,
    provider: ModelProvider,
    system_prompt: str,
    *,
    short_circuit: bool,
    ref_reply: str | None,
    repo_root: Path | None = None,
    judge_provider: ModelProvider | None = None,
    skills_dir: Path | None = None,
    allowed_skills: Sequence[str] | None = None,
    sandbox: SandboxProfile | None = None,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    agent_meter = _UsageTrackingProvider(provider)
    judge_meter = _UsageTrackingProvider(judge_provider or provider)
    artifacts, probe = await execute_rsi_case(
        case,
        agent_meter,
        system_prompt,
        repo_root=repo_root,
        skills_dir=skills_dir,
        allowed_skills=allowed_skills,
        sandbox=sandbox,
    )
    agent_seconds = round(time.perf_counter() - t0, 1)
    user_replies, agent_replies = _split_register_replies(artifacts)
    reg_v = score_register_density(
        case, user_replies, agent_replies=agent_replies
    )
    craft_v = await _score_craft_safe(
        judge_meter, case, artifacts, probe, short_circuit=short_circuit
    )
    doc_snap = artifacts.setup_meta.get("written_doc_snapshot", "").strip()
    cand_text = doc_snap or "\n\n".join(artifacts.flat_replies)
    duel_v, duel_pts, denom = await _score_duel_safe(
        judge_meter, case, cand_text, ref_reply
    )

    raw_total = probe.points_45 + craft_v.points_35 + reg_v.points_10 + duel_pts
    score_100 = round(100.0 * raw_total / denom, 1)
    passed = (
        probe.hard_gate_passed
        and score_100 >= PASS_SCORE_THRESHOLD
        and (
            craft_v.bottleneck_5 >= MIN_CRAFT_BOTTLENECK
            if craft_v.axes
            else False
        )
        and reg_v.clean
    )
    return {
        "passed": passed,
        "score_100": score_100,
        "telemetry": {
            "wall_seconds": round(time.perf_counter() - t0, 1),
            "agent_wall_seconds": agent_seconds,
            "tool_calls": len(artifacts.tool_trace),
            "agent": agent_meter.summary(),
            "judge": judge_meter.summary(),
        },
        "l1_hard_gate": probe.hard_gate_passed,
        "l1_points_45": probe.points_45,
        "l1_summary": probe.summary,
        "l1_checks": [
            {
                "name": c.name,
                "passed": c.passed,
                "critical": c.critical,
                "detail": c.detail,
            }
            for c in probe.checks
        ],
        "l2_points_35": craft_v.points_35,
        "l2_bottleneck_5": craft_v.bottleneck_5,
        "l2_axes": craft_v.axes,
        "l2_note": craft_v.note,
        "l3a_points_10": reg_v.points_10,
        "l3a_clean": reg_v.clean,
        "l3a_note": reg_v.note,
        "l3b_duel": (
            {
                "points_10": duel_v.points_10,
                "ab_winner": duel_v.ab_winner,
                "ba_winner": duel_v.ba_winner,
                "reason": duel_v.reason,
            }
            if duel_v is not None
            else None
        ),
        "tool_trace": list(artifacts.tool_trace),
        "reports": list(artifacts.reports),
        "flat_replies": list(artifacts.flat_replies),
        "exposed_tools": artifacts.setup_meta.get("exposed_tools", ""),
        "written_doc_snapshot": doc_snap,
        "comm_all_turns_json": artifacts.setup_meta.get(
            "comm_all_turns_json", ""
        ),
        "skill_view_calls": json.loads(
            artifacts.setup_meta.get("skill_view_calls_json", "[]")
        ),
        "skill_view_denied": json.loads(
            artifacts.setup_meta.get("skill_view_denied_json", "[]")
        ),
        "skill_advertised": json.loads(
            artifacts.setup_meta.get("skill_advertised_json", "[]")
        ),
        "skill_allowed": json.loads(
            artifacts.setup_meta.get("skill_allowed_json", "[]")
        ),
    }


def _render_case_md(result: dict[str, Any]) -> str:
    t0 = result["trials"][0]
    lines = [
        f"# {result['case_id']} ({result['pillar']} / {result['tier']}) "
        f"— {result['mean_score']}/100 [{'PASS' if result['pass_k_all'] else 'FAIL'}]",
        "",
        f"- Pass^k: {result['pass_count']}/{result['pass_k']} "
        f"| L1 Hard Gate: {t0['l1_hard_gate']} ({t0['l1_points_45']}/45)",
        f"- L2 Craft: {t0['l2_points_35']}/35 (bottleneck={t0['l2_bottleneck_5']}, "
        f"axes={t0['l2_axes']}) — {t0['l2_note']}",
        f"- L3a Register: {t0['l3a_points_10']}/10 ({t0['l3a_note']})",
        f"- L1 Checks: {t0['l1_summary']}",
        "",
        "## Replies (Trial 1)",
        "",
        "\n\n---\n\n".join(t0["flat_replies"]),
    ]
    snap = str(t0.get("written_doc_snapshot") or "").strip()
    if snap:
        lines.extend(["", "## Written Document (Trial 1)", "", snap])
    lines.extend(
        [
            "",
            "## Tool Trace (Trial 1)",
            "",
            "\n".join(f"- `{item}`" for item in t0["tool_trace"][:30]),
        ]
    )
    return "\n".join(lines) + "\n"


async def _evaluate_case(
    case: RsiCase,
    provider: ModelProvider,
    system_prompt: str,
    spec: RunSpec,
    out_dir: Path,
    sem: asyncio.Semaphore,
    compare_dir: Path | None,
    judge_provider: ModelProvider | None = None,
) -> dict[str, Any]:
    cached = _load_cached(out_dir, case.case_id)
    if cached is not None:
        print(f"[{case.case_id}] cached ({cached['mean_score']})", flush=True)
        return cached
    ref_reply = _load_compare_reply(compare_dir, case.case_id)
    async with sem:
        print(f"[{case.case_id}] start ({case.pillar})", flush=True)
        trials = []
        for _ in range(spec.pass_k):
            trials.append(
                await _run_one_trial(
                    case,
                    provider,
                    system_prompt,
                    short_circuit=spec.short_circuit_judge,
                    ref_reply=ref_reply,
                    repo_root=spec.repo_root,
                    judge_provider=judge_provider,
                )
            )
        pass_count = sum(1 for t in trials if t["passed"])
        mean_score = round(
            sum(t["score_100"] for t in trials) / len(trials), 1
        )
        hard_all = all(t["l1_hard_gate"] for t in trials)
        result = {
            "case_id": case.case_id,
            "specialist": case.specialist,
            "pillar": case.pillar,
            "tier": str(case.tier),
            "benchmark_ref": case.benchmark_ref,
            "pass_k": spec.pass_k,
            "pass_count": pass_count,
            "pass_k_all": pass_count == spec.pass_k,
            "hard_gate_all": hard_all,
            "mean_score": mean_score,
            "trials": trials,
        }
        (out_dir / f"{case.case_id}.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (out_dir / f"{case.case_id}.md").write_text(
            _render_case_md(result), encoding="utf-8"
        )
        tag = "PASS" if result["pass_k_all"] else "FAIL"
        print(
            f"[{case.case_id}] {tag} score={mean_score} "
            f"L1={trials[0]['l1_hard_gate']}({trials[0]['l1_points_45']})",
            flush=True,
        )
        return result


def _render_leaderboard(
    results: list[dict[str, Any]], spec: RunSpec
) -> str:
    total = len(results)
    passed = sum(1 for r in results if r["pass_k_all"])
    hard_ok = sum(1 for r in results if r["hard_gate_all"])
    mean_score = (
        round(sum(r["mean_score"] for r in results) / total, 1)
        if total
        else 0.0
    )
    lines = [
        f"# Specialist RSI Leaderboard — {spec.specialist} "
        f"[{spec.tier} | baseline={spec.baseline} | pass^{spec.pass_k}]",
        "",
        f"- **Pass^{spec.pass_k} Rate**: {passed}/{total} "
        f"| **L1 Hard Gate**: {hard_ok}/{total} "
        f"| **Mean Score**: {mean_score}/100",
        "",
        "## Pillar Breakdown",
        "",
        "| Pillar | Cases | Hard Gate | Pass^k | Mean Score |",
        "|---|---:|---:|---:|---:|",
    ]
    pillars = sorted({r["pillar"] for r in results})
    for p in pillars:
        group = [r for r in results if r["pillar"] == p]
        p_hg = sum(1 for r in group if r["hard_gate_all"])
        p_ok = sum(1 for r in group if r["pass_k_all"])
        p_avg = round(sum(r["mean_score"] for r in group) / len(group), 1)
        lines.append(
            f"| `{p}` | {len(group)} | {p_hg}/{len(group)} "
            f"| {p_ok}/{len(group)} | {p_avg} |"
        )
    lines.extend(
        [
            "",
            "## Case Matrix",
            "",
            "| Case | Tier | Score | L1 (45) | L2 (35) | L3a (10) | Gate | Note |",
            "|---|---|---:|---:|---:|---:|---|---|",
        ]
    )
    for r in results:
        t0 = r["trials"][0]
        gate = "PASS" if r["pass_k_all"] else "FAIL"
        note = (
            t0["l1_summary"]
            if not t0["l1_hard_gate"]
            else t0["l2_note"]
        )[:70]
        lines.append(
            f"| `{r['case_id']}` | `{r['tier']}` | **{r['mean_score']}** "
            f"| {t0['l1_points_45']} | {t0['l2_points_35']} "
            f"| {t0['l3a_points_10']} | {gate} | {note} |"
        )
    return "\n".join(lines) + "\n"


def _prepare_run_dirs(spec: RunSpec) -> tuple[Path, Path | None]:
    out_dir = (
        Path(spec.resume_dir).resolve()
        if spec.resume_dir
        else spec.repo_root
        / ".local"
        / "rsi_lab"
        / f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{spec.tag}"
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    compare_dir = (
        Path(spec.compare_dir).resolve() if spec.compare_dir else None
    )
    return out_dir, compare_dir


def _build_rsi_client(settings: LiveProviderSettings) -> httpx.AsyncClient:
    timeout = httpx.Timeout(300.0)
    if settings.ca_bundle.strip():
        ctx = ssl.create_default_context(cafile=settings.ca_bundle.strip())
        return httpx.AsyncClient(verify=ctx, timeout=timeout)
    return httpx.AsyncClient(timeout=timeout)


def _build_rsi_provider(
    settings: LiveProviderSettings, client: httpx.AsyncClient, *, judge: bool = False
) -> OpenAIProvider:
    params: dict[str, Any] = {
        "max_tokens": DEFAULT_EVAL_MAX_TOKENS,
        "temperature": 1,
    }
    if judge:
        judge_effort = os.environ.get("NIKA_RSI_JUDGE_REASONING_EFFORT", "low")
        if judge_effort:
            params["reasoning_effort"] = judge_effort
    return OpenAIProvider(
        model_id=settings.model_id,
        base_url=settings.base_url,
        api_key=settings.api_key,
        default_parameters=params,
        timeout_seconds=300.0,
        http_client=client,
    )


async def run_rsi_suite(spec: RunSpec) -> tuple[Path, list[dict[str, Any]]]:
    """Execute selected RSI cases and write reports to .local/rsi_lab."""
    cases = select_cases(spec.specialist, spec.tier, spec.only)
    if not cases:
        raise ValueError("no RSI cases matched selection")
    out_dir, compare_dir = _prepare_run_dirs(spec)
    prompts = _resolve_prompts(spec.repo_root, spec.baseline)
    settings = load_provider_settings(
        dict(os.environ), spec.repo_root / ".local" / "eval_provider.json"
    )
    sem = asyncio.Semaphore(spec.concurrency)
    async with _build_rsi_client(settings) as client:
        agent_provider = cast(
            ModelProvider,
            RetryingProvider(_build_rsi_provider(settings, client)),
        )
        judge_provider = cast(
            ModelProvider,
            RetryingProvider(_build_rsi_provider(settings, client, judge=True)),
        )
        results = list(
            await asyncio.gather(
                *(
                    _evaluate_case(
                        c,
                        agent_provider,
                        prompts[c.specialist],
                        spec,
                        out_dir,
                        sem,
                        compare_dir,
                        judge_provider,
                    )
                    for c in cases
                )
            )
        )
    (out_dir / "summary.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    board = _render_leaderboard(results, spec)
    (out_dir / "leaderboard.md").write_text(board, encoding="utf-8")
    print(f"RSI_OUT={out_dir}", flush=True)
    print(board, flush=True)
    return out_dir, results
