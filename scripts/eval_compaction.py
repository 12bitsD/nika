#!/usr/bin/env python3
"""Export real compaction cases and run offline v1/v2 A/B compaction eval."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from nextloop import (
    Event,
    EventType,
    LoopConfig,
    ModelProvider,
    ProviderError,
    SurfaceOp,
)
from nextloop.events.project import (
    compaction_events,
    make_compaction_request,
    parse_compaction_output,
    project_events,
)
from nextloop.execute.model import ModelCaller

from nika.config import ModelEntry, ProviderEntry
from nika.core.compaction_v2 import (
    COMPACTION_V2_PROFILE,
    COMPACTION_V2_SYSTEM_PROMPT,
    compaction_v2_parameters,
    resolve_compaction_profile,
    run_compaction_v2,
    surface_token_estimate,
    unfolded_surface_token_estimate,
    usage_dict,
)
from nika.eval.compaction.cases import (
    events_from_export,
    export_curated_cases,
    load_exported_cases,
)
from nika.eval.compaction.metrics import (
    DeterministicMetrics,
    JudgeScore,
    compute_deterministic_metrics,
    judge_compaction_output,
)
from nika.eval.runner import (
    build_http_client,
    build_openai_provider,
    load_provider_settings,
)
from nika.models.models import RoutingModelProvider


@dataclass(frozen=True)
class ProfileRunResult:
    profile: str
    output_text: str
    finish_reason: str
    usage: dict[str, int]
    duration_ms: float
    pre_tokens: int
    post_tokens: int
    retry_count: int
    gate_ok: bool
    gate_issues: tuple[str, ...]
    metrics: DeterministicMetrics
    judge: JudgeScore | None = None


async def _never_steer() -> bool:
    return False


def _post_tokens_for_summary(
    surface: Sequence[Event],
    summary: str,
    ledger: str,
    loop_cfg: LoopConfig,
    *,
    session_id: str,
    turn: int,
    retained_from_seq: int | None = None,
) -> int:
    try:
        epoch_events = compaction_events(
            summary,
            surface,
            turn=turn,
            step=1,
            retained_from_seq=retained_from_seq,
            ledger=ledger,
        )
    except Exception:  # noqa: BLE001 - unresolved historical tool intents
        return max(1, (len(summary) + len(ledger)) // 3)
    retained_from = epoch_events[0].payload.get("retained_from_seq")
    retained_seq = (
        retained_from
        if isinstance(retained_from, int) and not isinstance(retained_from, bool)
        else None
    )
    base_seq = surface[-1].seq + 1 if surface else 1
    post_surface = tuple(
        Event(
            session_id=session_id,
            seq=base_seq + idx,
            turn=ev.turn,
            step=ev.step,
            attempt=ev.attempt,
            writer_epoch=0,
            event_id=ev.event_id,
            event_type=ev.event_type,
            surface_op=ev.surface_op,
            payload=dict(ev.payload),
            occurred_at="",
        )
        for idx, ev in enumerate(epoch_events)
    ) + tuple(
        e
        for e in surface
        if retained_seq is not None
        and e.seq >= retained_seq
        and e.surface_op != SurfaceOp.EPOCH
    )
    return surface_token_estimate(
        post_surface, loop_cfg, session_id=session_id, turn=turn, step=1
    )


async def _run_profile_on_case(
    provider: ModelProvider,
    case: Mapping[str, Any],
    profile: str,
    *,
    context_window: int,
    temperature: float = 0.6,
) -> ProfileRunResult:
    surface = events_from_export(case)
    prior_ledger = str(case.get("prior_ledger") or "") or None
    session_id = str(case.get("session_id") or "eval")
    turn = int(case.get("turn") or 1)
    handles = case.get("active_handles")
    handle_map = handles if isinstance(handles, Mapping) else {}
    task_ids = [str(x) for x in handle_map.get("task_ids") or []]
    job_ids = [str(x) for x in handle_map.get("job_ids") or []]
    workdirs = [str(x) for x in handle_map.get("workdirs") or []]

    resolved = resolve_compaction_profile(profile)
    prompt = (
        COMPACTION_V2_SYSTEM_PROMPT
        if resolved == COMPACTION_V2_PROFILE
        else (
            "你负责将当前会话压缩为供后续轮次直接接续的上下文。只依据对话中已发生的事实，"
            "不编造，不复制明文密钥或 Token。\n\n"
            "严格按以下两个标题顺序输出（保留英文方括号标题，正文用简洁中文短句）：\n\n"
            "[Constraint ledger]\n"
            "「持久约束台账」：逐条列出用户硬约束、明确纠偏、安全红线与尚未失效的前置条件。"
            "仍生效的旧条目必须原样保留，不得改写、弱化或丢弃；仅在用户明确解除时移除。\n\n"
            "[Task summary]\n"
            "「任务状态快照」：1. 当前目标与范围；2. 已验证进展与关键坐标；"
            "3. 待决事项与下一步动作；4. 按需恢复入口（重要工具输出保留 event_id）。"
        )
    )
    loop_cfg = LoopConfig(
        system_prompt="You are Nika, a minimalist personal superagent.",
        compaction_prompt=prompt,
        context_window=context_window,
        output_reserve=8_192,
        parameters={"temperature": temperature},
        compaction_parameters=(
            compaction_v2_parameters()
            if resolved == COMPACTION_V2_PROFILE
            else {"thinking": {"type": "disabled"}, "reasoning_effort": "low"}
        ),
        compaction_ledger_enabled=resolved != "legacy",
    )
    caller = ModelCaller(
        provider, loop_cfg, has_steer=_never_steer, preview=None
    )
    pre_tokens = unfolded_surface_token_estimate(
        surface, loop_cfg, session_id=session_id, turn=turn
    )

    if resolved == COMPACTION_V2_PROFILE:
        outcome = await run_compaction_v2(
            caller,
            surface,
            loop_cfg,
            session_id=session_id,
            turn=turn,
            prior_ledger=prior_ledger,
        )
        raw_text = outcome.raw_output
        summary = outcome.summary
        ledger = outcome.ledger
        finish_reason = outcome.finish_reason
        usage = outcome.usage
        duration_ms = outcome.duration_ms
        retry_count = outcome.retry_count
        gate_ok = outcome.ok
        gate_issues = outcome.gate.issues
    else:
        projection = project_events(
            surface,
            session_id=session_id,
            turn=turn,
            step=1,
            config=loop_cfg,
            tools=(),
        )
        request = make_compaction_request(
            projection, loop_cfg, prior_ledger=prior_ledger
        )
        result = await caller.call(
            request, asyncio.Event(), purpose="compaction"
        )
        if result.error is not None:
            raise result.error
        response = result.response
        raw_text = response.content if response is not None else ""
        finish_reason = (
            str(response.finish_reason.value)
            if response is not None
            else "error"
        )
        usage = usage_dict(response.usage if response is not None else None)
        duration_ms = 0.0
        for ev in reversed(result.events):
            if ev.event_type == EventType.ASSISTANT_ATTEMPT:
                duration_ms = float(ev.payload.get("duration_ms") or 0.0)
                break
        retry_count = 0
        gate_ok = True
        gate_issues = ()
        if loop_cfg.compaction_ledger_enabled:
            summary, parsed_ledger = parse_compaction_output(
                raw_text, prior_ledger=prior_ledger
            )
            ledger = parsed_ledger or ""
        else:
            summary, ledger = raw_text.strip(), ""

    post_tokens = (
        _post_tokens_for_summary(
            surface, summary, ledger, loop_cfg, session_id=session_id, turn=turn
        )
        if summary
        else pre_tokens
    )
    metrics = compute_deterministic_metrics(
        raw_text,
        finish_reason=finish_reason,
        pre_tokens=pre_tokens,
        post_tokens=post_tokens,
        output_tokens=usage.get("output_tokens", 0),
        duration_ms=duration_ms,
        active_task_ids=task_ids,
        active_job_ids=job_ids,
        prior_ledger=prior_ledger or "",
        fallback_workdirs=workdirs,
        ledger_text=ledger,
    )
    return ProfileRunResult(
        profile=resolved,
        output_text=raw_text,
        finish_reason=finish_reason,
        usage=usage,
        duration_ms=duration_ms,
        pre_tokens=pre_tokens,
        post_tokens=post_tokens,
        retry_count=retry_count,
        gate_ok=gate_ok,
        gate_issues=gate_issues,
        metrics=metrics,
    )


def _run_offline_baseline(case: Mapping[str, Any]) -> ProfileRunResult:
    baseline = case.get("baseline")
    base = baseline if isinstance(baseline, Mapping) else {}
    summary = str(base.get("summary") or "")
    ledger = str(base.get("ledger") or "")
    output = str(base.get("output") or "") or (
        f"[Constraint ledger]\n{ledger or '- (none)'}\n\n[Task summary]\n{summary}"
    )
    handles = case.get("active_handles")
    handle_map = handles if isinstance(handles, Mapping) else {}
    raw_usage = base.get("usage")
    usage = usage_dict(raw_usage if isinstance(raw_usage, Mapping) else None)
    pre_bytes = int(case.get("pre_surface_payload_bytes") or 0)
    surface = events_from_export(case)
    if surface:
        pre_tokens = unfolded_surface_token_estimate(
            surface,
            LoopConfig(
                system_prompt="You are Nika, a minimalist personal superagent.",
                compaction_prompt="x",
            ),
            session_id=str(case.get("session_id") or "eval"),
            turn=int(case.get("turn") or 1),
        )
    else:
        pre_tokens = int(usage.get("input_tokens") or 0) or max(1, pre_bytes // 3)
    raw_retained = case.get("retained_from_seq")
    retained_seq = (
        raw_retained
        if isinstance(raw_retained, int) and not isinstance(raw_retained, bool)
        else None
    )
    if surface and summary:
        post_tokens = _post_tokens_for_summary(
            surface,
            summary,
            ledger,
            LoopConfig(system_prompt="", compaction_prompt="x"),
            session_id=str(case.get("session_id") or "eval"),
            turn=int(case.get("turn") or 1),
            retained_from_seq=retained_seq,
        )
    else:
        post_tokens = max(1, (len(summary) + len(ledger)) // 3)
    finish_reason = str(base.get("finish_reason") or "unknown")
    duration_ms = float(base.get("duration_ms") or 0.0)
    metrics = compute_deterministic_metrics(
        output,
        finish_reason=finish_reason,
        pre_tokens=pre_tokens,
        post_tokens=post_tokens,
        output_tokens=usage.get("output_tokens", 0),
        duration_ms=duration_ms,
        active_task_ids=[str(x) for x in handle_map.get("task_ids") or []],
        active_job_ids=[str(x) for x in handle_map.get("job_ids") or []],
        prior_ledger=str(case.get("prior_ledger") or ""),
        fallback_workdirs=[str(x) for x in handle_map.get("workdirs") or []],
        ledger_text=ledger,
    )
    return ProfileRunResult(
        profile="baseline",
        output_text=output,
        finish_reason=finish_reason,
        usage=usage,
        duration_ms=duration_ms,
        pre_tokens=pre_tokens,
        post_tokens=post_tokens,
        retry_count=0,
        gate_ok=metrics.both_headers and not metrics.truncated_length,
        gate_issues=(),
        metrics=metrics,
    )


def _render_markdown(
    rows: Sequence[tuple[str, ProfileRunResult]],
    aggregates: Mapping[str, dict[str, Any]],
    *,
    judge_skipped_reason: str = "",
) -> str:
    lines = [
        "# Nika Compaction Offline Eval Report",
        "",
        "## Aggregate A/B Summary",
        "",
        "| Profile | Cases | Headers OK | LENGTH Trunc | Gate OK | Handle Recall | Ledger Coverage | Path Conflicts | Avg Ratio | Judge Overall |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for profile, agg in aggregates.items():
        judge = agg.get("judge_overall")
        judge_str = f"{judge:.2f}" if isinstance(judge, float) else "—"
        lines.append(
            f"| {profile} | {agg['count']} | {agg['headers_rate']:.0%} | "
            f"{agg['trunc_rate']:.0%} | {agg['gate_rate']:.0%} | "
            f"{agg['handle_recall']:.0%} | {agg['ledger_coverage']:.0%} | "
            f"{agg['path_conflicts']} | {agg['avg_compression_ratio']:.1%} | {judge_str} |"
        )
    if judge_skipped_reason:
        lines.extend(["", f"> LLM Judge skipped: {judge_skipped_reason}"])
    lines.extend(
        [
            "",
            "## Per-Case Detail",
            "",
            "| Case | Profile | Headers | Finish | Handle Recall | Ledger Cov | Path Conflict | Retry | Judge (CF/SF/FA/LH) |",
            "|---|---|---|---|---:|---:|---|---:|---|",
        ]
    )
    for case_id, row in rows:
        m = row.metrics
        j = row.judge
        j_str = (
            f"{j.constraint_fidelity}/{j.state_freshness}/{j.factuality}/{j.ledger_hygiene}"
            if j is not None
            else "—"
        )
        lines.append(
            f"| {case_id} | {row.profile} | {'OK' if m.both_headers else 'MISS'} | "
            f"{row.finish_reason} | {m.handle_recall:.0%} | {m.ledger_coverage:.0%} | "
            f"{'YES' if m.ledger_summary_path_conflict else 'no'} | {row.retry_count} | {j_str} |"
        )
        for conflict in m.path_conflicts:
            lines.append(f"  - ⚠️ {conflict}")
    return "\n".join(lines) + "\n"


def _aggregate(
    rows: Sequence[tuple[str, ProfileRunResult]],
) -> dict[str, dict[str, Any]]:
    by_profile: dict[str, list[ProfileRunResult]] = {}
    for _, row in rows:
        by_profile.setdefault(row.profile, []).append(row)
    out: dict[str, dict[str, Any]] = {}
    for profile, items in by_profile.items():
        n = len(items)
        judged = [r.judge.overall for r in items if r.judge is not None]
        out[profile] = {
            "count": n,
            "headers_rate": sum(r.metrics.both_headers for r in items) / n,
            "trunc_rate": sum(r.metrics.truncated_length for r in items) / n,
            "gate_rate": sum(r.gate_ok for r in items) / n,
            "handle_recall": sum(r.metrics.handle_recall for r in items) / n,
            "ledger_coverage": sum(r.metrics.ledger_coverage for r in items) / n,
            "path_conflicts": sum(r.metrics.ledger_summary_path_conflict for r in items),
            "avg_compression_ratio": sum(r.metrics.compression_ratio for r in items) / n,
            "judge_overall": sum(judged) / len(judged) if judged else None,
        }
    return out


def _build_router(
    settings: Any, client: Any, context_window: int
) -> RoutingModelProvider:
    backend = build_openai_provider(settings, client)
    entry = ProviderEntry(
        name="eval",
        protocol="openai",
        base_url=settings.base_url,
        api_key_env="NIKA_EVAL_API_KEY",
    )
    model = ModelEntry(
        alias="eval",
        provider="eval",
        model_id=settings.model_id,
        context_window=context_window,
    )
    return RoutingModelProvider(
        models={"eval": model},
        backends={"eval": backend},
        providers={"eval": entry},
        model_alias="eval",
    )


def _report_paths(out: Path) -> tuple[Path, Path]:
    if out.suffix == ".json":
        return out, out.with_suffix(".md")
    return out / "eval_report.json", out / "eval_report.md"


def _is_transient_error(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if not isinstance(exc, ProviderError):
        return False
    if exc.retryable:
        return True
    code = str(exc.code or "").strip()
    if not (len(code) == 3 and code.isdigit()):
        match = re.search(
            r"(?:\bHTTP(?:/\d(?:\.\d)?)?(?:\s+Error)?[:\s]+"
            r"|\bError\s+code[:\s]+|^)(\d{3})\b",
            str(exc),
            re.IGNORECASE,
        )
        code = match.group(1) if match else ""
    return code in ("408", "409", "429") or (
        len(code) == 3 and code.startswith("5") and code.isdigit()
    )


async def _retry_transient(
    fn: Any, *, attempts: int = 4, base_delay: float = 2.0
) -> Any:
    """Retry transient gateway errors (429/5xx/timeouts) with bounded backoff."""
    for idx in range(attempts):
        try:
            return await fn()
        except (ProviderError, TimeoutError) as exc:
            if idx + 1 >= attempts or not _is_transient_error(exc):
                raise
            await asyncio.sleep(base_delay * (2**idx))


async def _run_eval(args: argparse.Namespace, repo_root: Path) -> int:
    del repo_root
    cases = load_exported_cases(args.cases)
    if not cases:
        print(f"No cases found at {args.cases}", file=sys.stderr)
        return 1
    profiles = [p.strip() for p in str(args.profiles).split(",") if p.strip()]
    concurrency = max(1, int(args.concurrency))
    sem = asyncio.Semaphore(concurrency)
    try:
        temperature = float(os.environ.get("NIKA_EVAL_TEMPERATURE", "0.6"))
    except ValueError:
        temperature = 0.6
    judge_note = ""

    if args.offline_baseline:
        judge_provider: ModelProvider | None = None
        client_ctx = None
        if not args.skip_judge:
            try:
                settings = load_provider_settings(
                    os.environ, Path(args.provider_config)
                )
                client_ctx = build_http_client(settings)
                judge_provider = build_openai_provider(settings, client_ctx)
            except (RuntimeError, ValueError, OSError) as exc:
                judge_note = str(exc)

        async def _baseline_one(case: Mapping[str, Any]) -> tuple[str, ProfileRunResult]:
            cid = str(case.get("case_id") or "case")
            row = _run_offline_baseline(case)
            if judge_provider is not None:
                async with sem:
                    judged = await _retry_transient(
                        lambda: judge_compaction_output(
                            judge_provider, case, row.output_text
                        )
                    )
                row = replace(row, judge=judged)
            return cid, row

        try:
            rows = list(await asyncio.gather(*(_baseline_one(c) for c in cases)))
        finally:
            if client_ctx is not None:
                await client_ctx.aclose()
    else:
        settings = load_provider_settings(
            os.environ, Path(args.provider_config)
        )
        async with build_http_client(settings) as client:
            router = _build_router(settings, client, args.context_window)

            async def _live_one(
                case: Mapping[str, Any], profile: str
            ) -> tuple[str, ProfileRunResult]:
                cid = str(case.get("case_id") or "case")
                async with sem:
                    row = await _retry_transient(
                        lambda: _run_profile_on_case(
                            router,
                            case,
                            profile,
                            context_window=args.context_window,
                            temperature=temperature,
                        )
                    )
                    if not args.skip_judge:
                        judged = await _retry_transient(
                            lambda: judge_compaction_output(
                                router, case, row.output_text
                            )
                        )
                        row = replace(row, judge=judged)
                return cid, row

            try:
                rows = list(
                    await asyncio.gather(
                        *(
                            _live_one(case, profile)
                            for case in cases
                            for profile in profiles
                        )
                    )
                )
            finally:
                await router.close()
        if args.skip_judge:
            judge_note = "--skip-judge"

    aggregates = _aggregate(rows)
    json_path, md_path = _report_paths(Path(args.out))
    json_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "mode": "offline_baseline" if args.offline_baseline else "live",
        "judge_skipped_reason": judge_note,
        "aggregates": aggregates,
        "results": [
            {"case_id": cid, **asdict(row)} for cid, row in rows
        ],
    }
    json_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    md_path.write_text(
        _render_markdown(rows, aggregates, judge_skipped_reason=judge_note),
        encoding="utf-8",
    )
    print(f"Wrote {json_path} and {md_path}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    repo_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description="Nika Compaction v1/v2 offline eval & case exporter"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    exp = sub.add_parser("export", help="Export real cases from nika.db (ro)")
    exp.add_argument("--db", default=str(Path.home() / ".nika" / "nika.db"))
    exp.add_argument("--out", required=True)
    exp.add_argument("--session-id", default=None)
    exp.add_argument("--seq", type=int, default=None)

    run = sub.add_parser("run", help="Run v1/v2 A/B eval or score baselines")
    run.add_argument("--cases", required=True)
    run.add_argument("--out", required=True)
    run.add_argument("--profiles", default="improved,v2")
    run.add_argument("--offline-baseline", action="store_true")
    run.add_argument("--skip-judge", action="store_true")
    run.add_argument("--context-window", type=int, default=1_048_576)
    run.add_argument("--concurrency", type=int, default=4)
    run.add_argument(
        "--provider-config",
        default=str(repo_root / ".local" / "eval_provider.json"),
    )
    args = parser.parse_args(argv)

    if args.command == "export":
        exported = export_curated_cases(
            args.db,
            args.out,
            session_id=args.session_id,
            compaction_seq=args.seq,
        )
        print(
            f"Exported {len(exported)} case(s) to {args.out}: "
            + ", ".join(str(c["case_id"]) for c in exported)
        )
        return 0
    return asyncio.run(_run_eval(args, repo_root))


if __name__ == "__main__":
    raise SystemExit(main())
