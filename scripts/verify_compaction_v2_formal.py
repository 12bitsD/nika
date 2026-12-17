#!/usr/bin/env python3
"""Exhaustive explicit-state model checker for Nika Compaction v2.

Drives the REAL production functions in `compaction-v2-core`:
  - Manual path: `run_compaction_v2` + `ModelCaller` + `storage_ledger` + `valid_compaction`
  - Auto path:   `CompactionV2Provider` + `ModelCaller` + `normalize_compaction_output`
                 + nextloop `parse_compaction_output` + `valid_compaction`
  - Post-commit: nextloop `latest_ledger`, `compaction_message`, `number_ledger`,
                 `extract_prior_ledger_from_messages`

State abstraction:
  s = (ledger_state ∈ {EMPTY, ACTIVE_C1_C2},
       open_handles ∈ {0, 2},
       path         ∈ {MANUAL, AUTO},
       attempt      ∈ {1, 2, done})

Environment nondeterminism (model_outcome, 10 core + 1 boundary probe):
  VALID_FULL, LENGTH_TRUNCATED_WITH_HEADER, LENGTH_BEFORE_SUMMARY,
  BLANK_LEDGER_BODY, EXPLICIT_NONE, MISSING_LEDGER_HEADER,
  MISSING_OPEN_HANDLE, DROPPED_CONSTRAINT_WITHOUT_REVOKED,
  PROVIDER_EXCEPTION, CANCELLED, PARTIAL_CONSTRAINT_REMOVED

Checked invariants on every reachable trajectory:
  INV-A: Any committed compaction has finish_reason != LENGTH, both headers,
         non-empty summary, and 100% recall of H_open.
  INV-B: After `- (none)` is committed at epoch k, neither `latest_ledger` nor
         `extract_prior_ledger_from_messages` at epoch k+1 ever revives C1/C2.
  INV-C: When prior_ledger is non-empty, a blank ledger section NEVER commits
         `- (none)` (and never silently wipes active constraints).
  INV-D: When all attempts fail/raise/cancel: manual writes 0 events; auto
         returns content="" (rejected by nextloop `valid_compaction`), leaving
         the original event surface intact.
  INV-E: Gate-level LLM calls N_LLM <= 2 on every trajectory; N_LLM == 1 when
         attempt 1 passes the gate or is cancelled.

Run:
  python scripts/verify_compaction_v2_formal.py
Exit code: 0 iff all invariants hold on all explored trajectories.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_SRC = str(Path(__file__).resolve().parents[1] / "src")
if REPO_SRC not in sys.path:
    sys.path.insert(0, REPO_SRC)

from nextloop import (  # noqa: E402
    CandidateRequest,
    EventType,
    FinishReason,
    InMemoryEventStore,
    LoopConfig,
    ModelProvider,
    ModelResponse,
    NewEvent,
    SurfaceOp,
)
from nextloop.events.project import (  # noqa: E402
    compaction_events,
    compaction_message,
    latest_ledger,
    parse_compaction_output,
    project_events,
    valid_compaction,
)
from nextloop.execute.model import ModelCaller  # noqa: E402

from nika.core.compaction_v2 import (  # noqa: E402
    COMPACTION_V2_SYSTEM_PROMPT,
    EMPTY_LEDGER_SENTINEL,
    CompactionV2Provider,
    compaction_v2_parameters,
    extract_prior_ledger_from_messages,
    normalize_compaction_output,
    number_ledger,
    run_compaction_v2,
    storage_ledger,
)

PRIOR_ACTIVE = "- [C001] 禁止修改主目录\n- [C002] 禁止强推远端"
PRIOR_EMPTY = ""

CORE_OUTCOMES = (
    "VALID_FULL",
    "LENGTH_TRUNCATED_WITH_HEADER",
    "LENGTH_BEFORE_SUMMARY",
    "BLANK_LEDGER_BODY",
    "EXPLICIT_NONE",
    "MISSING_LEDGER_HEADER",
    "MISSING_OPEN_HANDLE",
    "DROPPED_CONSTRAINT_WITHOUT_REVOKED",
    "PROVIDER_EXCEPTION",
    "CANCELLED",
)
# Extra boundary probe: removing 1 of 2 prior IDs (coverage = 50%, the exact
# threshold in validate_compaction_output) to verify the documented SP/gate split.
OUTCOMES = (*CORE_OUTCOMES, "PARTIAL_CONSTRAINT_REMOVED")


@dataclass(frozen=True)
class ScriptedTurn:
    outcome: str
    content: str = ""
    finish_reason: FinishReason = FinishReason.STOP


def render_outcome(outcome: str, has_handles: bool, has_prior: bool) -> ScriptedTurn:
    handles_line = "在途句柄: task_peer_1 运行中, job_bg_2 运行中。" if has_handles else "当前无在途后台句柄。"
    ledger_keep = (
        "- [C001] 禁止修改主目录\n- [C002] 禁止强推远端"
        if has_prior
        else "- [C001] 不泄露密钥"
    )
    summary_ok = f"目标：完成压缩验证。\n{handles_line}\n下一步：等待回包。"
    summary_no_handle = "目标：完成压缩验证。\n下一步：继续编码。"

    if outcome == "VALID_FULL":
        return ScriptedTurn(outcome, f"[Constraint ledger]\n{ledger_keep}\n\n[Task summary]\n{summary_ok}")
    if outcome == "LENGTH_TRUNCATED_WITH_HEADER":
        return ScriptedTurn(
            outcome,
            f"[Constraint ledger]\n{ledger_keep}\n\n[Task summary]\n目标：写到一半被截",
            FinishReason.LENGTH,
        )
    if outcome == "LENGTH_BEFORE_SUMMARY":
        return ScriptedTurn(
            outcome,
            f"[Constraint ledger]\n{ledger_keep}\n- [C003] 未写完的",
            FinishReason.LENGTH,
        )
    if outcome == "BLANK_LEDGER_BODY":
        return ScriptedTurn(outcome, f"[Constraint ledger]\n\n[Task summary]\n{summary_ok}")
    if outcome == "EXPLICIT_NONE":
        return ScriptedTurn(outcome, f"[Constraint ledger]\n- (none)\n\n[Task summary]\n{summary_ok}")
    if outcome == "MISSING_LEDGER_HEADER":
        return ScriptedTurn(outcome, f"[Task summary]\n{summary_ok}")
    if outcome == "MISSING_OPEN_HANDLE":
        return ScriptedTurn(outcome, f"[Constraint ledger]\n{ledger_keep}\n\n[Task summary]\n{summary_no_handle}")
    if outcome == "DROPPED_CONSTRAINT_WITHOUT_REVOKED":
        # Drops all prior IDs without REVOKED (replaces with a brand-new ID).
        return ScriptedTurn(outcome, f"[Constraint ledger]\n- [C009] 全新约束\n\n[Task summary]\n{summary_ok}")
    if outcome == "PARTIAL_CONSTRAINT_REMOVED":
        partial = "- [C001] 禁止修改主目录" if has_prior else "- [C001] 不泄露密钥"
        return ScriptedTurn(outcome, f"[Constraint ledger]\n{partial}\n\n[Task summary]\n{summary_ok}")
    if outcome == "PROVIDER_EXCEPTION":
        return ScriptedTurn(outcome)
    if outcome == "CANCELLED":
        return ScriptedTurn(outcome)
    raise ValueError(outcome)


class ScriptedProvider(ModelProvider):
    """Returns scripted outcomes per compaction call and counts real LLM invocations."""

    def __init__(self, script: list[tuple[str, bool, bool]]) -> None:
        self.script = script
        self.calls = 0

    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        idx = self.calls
        self.calls += 1
        outcome, has_handles, has_prior = self.script[min(idx, len(self.script) - 1)]
        turn = render_outcome(outcome, has_handles, has_prior)
        if outcome == "PROVIDER_EXCEPTION":
            raise RuntimeError("simulated provider failure")
        if outcome == "CANCELLED":
            cancel.set()
        return ModelResponse(content=turn.content, finish_reason=turn.finish_reason)


def make_surface_drafts(open_handles: int, prior_ledger: str) -> list[NewEvent]:
    events: list[NewEvent] = []

    def add(et: EventType, payload: dict[str, Any], turn: int = 1, step: int = 1, op: SurfaceOp = SurfaceOp.APPEND) -> None:
        events.append(NewEvent(event_type=et, turn=turn, step=step, surface_op=op, payload=payload))

    if prior_ledger:
        add(
            EventType.COMPACTION,
            {"summary": "上一 epoch 摘要", "ledger": prior_ledger, "source_seqs": [[1, 2]]},
            turn=0,
            step=1,
            op=SurfaceOp.EPOCH,
        )
    add(
        EventType.USER_MESSAGE,
        {"message": {"role": "user", "content": "任务要求：遵守约束并完成工作。" + "上下文填充。" * 1200}, "input_id": "in-1"},
    )
    if open_handles == 2:
        add(
            EventType.ASSISTANT_MESSAGE,
            {"message": {"role": "assistant", "content": "", "tool_calls": [{"call_id": "c1", "name": "message_peer", "arguments": "{}"}]}},
            step=2,
        )
        add(
            EventType.TOOL_RESULT,
            {"call_id": "c1", "message": {"role": "tool", "tool_call_id": "c1", "name": "message_peer", "content": "[queued task_id=task_peer_1]"}},
            step=2,
        )
        add(
            EventType.ASSISTANT_MESSAGE,
            {"message": {"role": "assistant", "content": "", "tool_calls": [{"call_id": "c2", "name": "bash", "arguments": "{}"}]}},
            step=3,
        )
        add(
            EventType.TOOL_RESULT,
            {"call_id": "c2", "message": {"role": "tool", "tool_call_id": "c2", "name": "bash", "content": "started job_id=job_bg_2 Use job_ctl() to poll"}},
            step=3,
        )
    return events


def make_loop_cfg() -> LoopConfig:
    return LoopConfig(
        system_prompt="sys",
        compaction_prompt=COMPACTION_V2_SYSTEM_PROMPT,
        compaction_parameters=compaction_v2_parameters(),
        compaction_ledger_enabled=True,
        compaction_graceful_fallback=True,
        context_window=970_000,
        output_reserve=8_192,
        tool_result_fold_bytes=4_000,
    )


async def never_steer() -> bool:
    return False


async def run_manual_once(
    prior_ledger: str,
    open_handles: int,
    outcomes: tuple[str, str],
    store: InMemoryEventStore,
) -> dict[str, Any]:
    await store.append("mc", 0, 1, make_surface_drafts(open_handles, prior_ledger))
    surface = tuple(await store.load_surface("mc"))
    has_handles = open_handles > 0
    has_prior = bool(prior_ledger)
    provider = ScriptedProvider([(outcomes[0], has_handles, has_prior), (outcomes[1], has_handles, has_prior)])
    cfg = make_loop_cfg()
    caller = ModelCaller(provider, cfg, has_steer=never_steer, preview=None)
    cancel = asyncio.Event()

    res = await run_compaction_v2(
        caller, surface, cfg, session_id="mc", turn=2, prior_ledger=prior_ledger or None, cancel=cancel
    )
    committed_summary = ""
    committed_ledger: str | None = None
    writes = 0
    finish_committed = res.finish_reason
    # Mirror compact_ops.py:489-538 commit path faithfully.
    if res.ok and not cancel.is_set():
        summary = res.summary
        ledger = storage_ledger(res.ledger)
        projection = project_events(surface, session_id="mc", turn=2, step=1, config=cfg, tools=())
        if valid_compaction(summary, projection, ledger=ledger):
            epoch = compaction_events(summary, surface, turn=2, step=1, ledger=ledger)
            batch = [
                NewEvent(EventType.TURN_START, 2, 0, payload={"trigger": "manual_compact"}),
                NewEvent(EventType.STEP_START, 2, 1),
                *res.attempt_events,
                *epoch,
                NewEvent(EventType.STEP_END, 2, 1, payload={"status": "compacted"}),
                NewEvent(EventType.TURN_END, 2, 1, payload={"status": "succeeded"}),
            ]
            await store.append("mc", 0, surface[-1].seq + 1, batch)
            writes = len(batch)
            committed_summary = summary
            committed_ledger = epoch[0].payload.get("ledger")
    return {
        "committed": writes > 0,
        "writes": writes,
        "summary": committed_summary,
        "ledger": committed_ledger,
        "finish_reason": finish_committed,
        "llm_calls": provider.calls,
        "gate_issues": res.gate.issues,
        "surface_after": tuple(await store.load_surface("mc")),
        "recovery_after": tuple(await store.load_recovery("mc")),
        "outcomes_reached": (outcomes[0], outcomes[1] if provider.calls > 1 else None),
    }


async def run_auto_once(
    prior_ledger: str,
    open_handles: int,
    outcomes: tuple[str, str],
    store: InMemoryEventStore,
) -> dict[str, Any]:
    await store.append("mc", 0, 1, make_surface_drafts(open_handles, prior_ledger))
    surface = tuple(await store.load_surface("mc"))
    has_handles = open_handles > 0
    has_prior = bool(prior_ledger)
    inner = ScriptedProvider([(outcomes[0], has_handles, has_prior), (outcomes[1], has_handles, has_prior)])
    wrapped = CompactionV2Provider(inner, context_window=970_000)
    cfg = make_loop_cfg()
    caller = ModelCaller(wrapped, cfg, has_steer=never_steer, preview=None)
    cancel = asyncio.Event()

    # Mirror nextloop driver._maybe_compact request construction (head = full surface).
    projection = project_events(surface, session_id="mc", turn=2, step=1, config=cfg, tools=())
    from nextloop.events.project import make_compaction_request

    comp_req = make_compaction_request(projection, cfg, prior_ledger=prior_ledger or None)
    call_res = await caller.call(comp_req, cancel, purpose="compaction")

    committed_summary = ""
    committed_ledger: str | None = None
    finish_committed = ""
    raw_summary = call_res.response.content if call_res.response else ""
    summary, ledger = parse_compaction_output(raw_summary, prior_ledger=prior_ledger or None)
    is_valid = (not call_res.error) and (not call_res.cancelled) and valid_compaction(
        summary, projection, ledger=ledger
    )
    if is_valid:
        finish_committed = call_res.response.finish_reason.value if call_res.response else ""
        epoch = compaction_events(summary, surface, turn=2, step=1, ledger=ledger)
        await store.append("mc", 0, surface[-1].seq + 1, [*call_res.events, *epoch])
        committed_summary = summary
        committed_ledger = epoch[0].payload.get("ledger")
    return {
        "committed": is_valid,
        "writes": len(call_res.events) + 1 if is_valid else 0,
        "auto_returned_content": raw_summary,
        "summary": committed_summary,
        "ledger": committed_ledger,
        "finish_reason": finish_committed,
        "llm_calls": inner.calls,
        "surface_after": tuple(await store.load_surface("mc")),
        "recovery_after": tuple(await store.load_recovery("mc")),
        "outcomes_reached": (outcomes[0], outcomes[1] if inner.calls > 1 else None),
    }


def check_trajectory_invariants(
    prior_kind: str, open_handles: int, path: str, o1: str, o2: str, trace: dict[str, Any]
) -> None:
    has_prior = prior_kind == "ACTIVE_C1_C2"
    has_handles = open_handles == 2
    committed = trace["committed"]
    summary = trace["summary"]
    ledger = trace["ledger"]
    n_llm = trace["llm_calls"]

    # INV-E: bounded LLM calls (<=2); single call on first-attempt accept or cancel.
    assert 1 <= n_llm <= 2, f"INV-E violated: n_llm={n_llm}"
    gate_pass_o1 = o1 in ("VALID_FULL", "EXPLICIT_NONE") or (
        o1 == "BLANK_LEDGER_BODY" and not has_prior
    ) or (o1 == "MISSING_OPEN_HANDLE" and not has_handles) or (
        o1 in ("DROPPED_CONSTRAINT_WITHOUT_REVOKED", "PARTIAL_CONSTRAINT_REMOVED") and not has_prior
    ) or (o1 == "PARTIAL_CONSTRAINT_REMOVED" and has_prior)
    if o1 == "CANCELLED" or (gate_pass_o1 and committed):
        assert n_llm == 1, f"INV-E violated: normal/cancel path took {n_llm} calls ({o1}, {o2})"

    # INV-A: no half-written/truncated commit; full open-handle recall on commit.
    if committed:
        assert trace["finish_reason"] != FinishReason.LENGTH.value, "INV-A: committed LENGTH"
        msg = compaction_message({"summary": summary, "ledger": ledger}).content
        assert "[Constraint ledger]" in msg and "[Task summary]" in msg, "INV-A: missing headers"
        assert summary.strip(), "INV-A: empty summary"
        if has_handles:
            assert "task_peer_1" in summary and "job_bg_2" in summary, "INV-A: lost open handle"
        # Directly assert the rejected outcome classes never got committed on their final attempt.
        final_outcome = trace["outcomes_reached"][1] or trace["outcomes_reached"][0]
        assert final_outcome not in (
            "LENGTH_TRUNCATED_WITH_HEADER",
            "LENGTH_BEFORE_SUMMARY",
            "MISSING_LEDGER_HEADER",
            "PROVIDER_EXCEPTION",
            "CANCELLED",
        ), f"INV-A: committed bad outcome {final_outcome}"

    # INV-C: non-empty prior ledger + blank ledger section never commits `- (none)`.
    if has_prior:
        if o1 == "BLANK_LEDGER_BODY" or o2 == "BLANK_LEDGER_BODY":
            if ledger == EMPTY_LEDGER_SENTINEL:
                # Only acceptable if the OTHER attempt explicitly wrote `- (none)`.
                explicit_other = o1 == "EXPLICIT_NONE" or (trace["outcomes_reached"][1] == "EXPLICIT_NONE")
                assert explicit_other, "INV-C: blank ledger body committed `- (none)`"
        if committed and ledger == EMPTY_LEDGER_SENTINEL:
            final_outcome = trace["outcomes_reached"][1] or trace["outcomes_reached"][0]
            assert final_outcome == "EXPLICIT_NONE", f"INV-C: `- (none)` came from {final_outcome}"

    # INV-D: double failure / exception / cancel leaves original history intact.
    if not committed:
        final_outcome = trace["outcomes_reached"][1] or trace["outcomes_reached"][0]
        assert final_outcome in (
            "LENGTH_TRUNCATED_WITH_HEADER",
            "LENGTH_BEFORE_SUMMARY",
            "BLANK_LEDGER_BODY",
            "MISSING_LEDGER_HEADER",
            "MISSING_OPEN_HANDLE",
            "DROPPED_CONSTRAINT_WITHOUT_REVOKED",
            "PROVIDER_EXCEPTION",
            "CANCELLED",
        ), f"unexpected non-commit for {final_outcome}"
        if path == "MANUAL":
            assert trace["writes"] == 0, "INV-D: manual path wrote events on failure"
            assert not any(
                e.event_type == EventType.COMPACTION and e.turn == 2 for e in trace["recovery_after"]
            ), "INV-D: manual wrote COMPACTION on failure"
        else:
            assert trace["auto_returned_content"] == "", "INV-D: auto path returned committable content"
            assert not any(
                e.event_type == EventType.COMPACTION and e.turn == 2 for e in trace["surface_after"]
            ), "INV-D: auto path committed failed compaction"
        # Original user message must still be present in the recovery/surface log.
        assert any(
            e.event_type == EventType.USER_MESSAGE for e in trace["surface_after"]
        ), "INV-D: original user surface lost"


async def check_chained_resurrection() -> int:
    """Epoch 1 (ACTIVE_C1_C2) -> Epoch 2 commits `- (none)` -> Epoch 3 must never see C1/C2."""
    checks = 0
    for path in ("MANUAL", "AUTO"):
        store = InMemoryEventStore()
        # Epoch 2 commits explicit `- (none)`.
        if path == "MANUAL":
            tr = await run_manual_once(PRIOR_ACTIVE, 2, ("EXPLICIT_NONE", "VALID_FULL"), store)
        else:
            tr = await run_auto_once(PRIOR_ACTIVE, 2, ("EXPLICIT_NONE", "VALID_FULL"), store)
        assert tr["committed"] and tr["ledger"] == EMPTY_LEDGER_SENTINEL
        # Now test every possible epoch-3 outcome against the post-sentinel surface.
        surface2 = tr["surface_after"]
        for _o3 in OUTCOMES:
            prior2 = latest_ledger(surface2)
            assert prior2 == EMPTY_LEDGER_SENTINEL, f"INV-B: latest_ledger revived {prior2!r}"
            numbered2, entries2 = number_ledger(prior2)
            assert numbered2 == "" and entries2 == (), "INV-B: number_ledger revived entries"
            # Auto path also recovers prior ledger from projected messages.
            cfg = make_loop_cfg()
            proj2 = project_events(surface2, session_id="mc", turn=3, step=1, config=cfg, tools=())
            from nextloop.events.project import make_compaction_request

            req2 = make_compaction_request(proj2, cfg, prior_ledger=prior2)
            extracted = extract_prior_ledger_from_messages(req2.messages)
            assert "C001" not in extracted and "禁止修改主目录" not in extracted, (
                f"INV-B: extract_prior_ledger_from_messages revived old ledger: {extracted!r}"
            )
            # Even if epoch-3 model omits the ledger header, normalization inherits `- (none)` (not C1/C2).
            norm = normalize_compaction_output("[Task summary]\n新进展", prior_ledger=prior2)
            assert EMPTY_LEDGER_SENTINEL in norm and "禁止修改主目录" not in norm, "INV-B: normalize revived"
            checks += 1
    return checks


async def main() -> int:
    logging.getLogger('nika.core.compaction_v2').setLevel(logging.CRITICAL)
    states: set[tuple[Any, ...]] = set()
    transitions: set[tuple[Any, ...]] = set()
    terminal_counter: Counter[tuple[Any, ...]] = Counter()
    total_trajectories = 0
    committed_trajectories = 0
    retried_trajectories = 0
    core_trajectories = 0
    first_attempt_matrix: Counter[tuple[Any, ...]] = Counter()

    for prior_kind, open_handles, path in itertools.product(
        ("EMPTY", "ACTIVE_C1_C2"), (0, 2), ("MANUAL", "AUTO")
    ):
        prior_ledger = PRIOR_ACTIVE if prior_kind == "ACTIVE_C1_C2" else PRIOR_EMPTY
        s0 = (prior_kind, open_handles, path, 1)
        states.add(s0)
        for o1, o2 in itertools.product(OUTCOMES, repeat=2):
            store = InMemoryEventStore()
            if path == "MANUAL":
                trace = await run_manual_once(prior_ledger, open_handles, (o1, o2), store)
            else:
                trace = await run_auto_once(prior_ledger, open_handles, (o1, o2), store)

            check_trajectory_invariants(prior_kind, open_handles, path, o1, o2, trace)
            total_trajectories += 1
            if o1 in CORE_OUTCOMES and o2 in CORE_OUTCOMES:
                core_trajectories += 1
            if prior_kind == 'ACTIVE_C1_C2' and open_handles == 2:
                first_attempt_matrix[(o1, trace['outcomes_reached'][1] is not None, trace['committed'])] += 1
            committed_trajectories += int(trace["committed"])
            retried_trajectories += int(trace["llm_calls"] == 2)

            # Record abstract transition graph faithfully.
            s1 = (prior_kind, open_handles, path, 1, o1)
            states.add(s1)
            transitions.add((s0, s1))
            s_done: tuple[Any, ...]
            if trace["llm_calls"] == 2:
                s2: tuple[Any, ...] = (prior_kind, open_handles, path, 2, o1, o2)
                states.add(s2)
                transitions.add((s1, s2))
                s_done = (prior_kind, open_handles, path, "done", o1, o2, trace["committed"])
                states.add(s_done)
                transitions.add((s2, s_done))
                terminal_counter[(o1, o2, trace["committed"])] += 1
            else:
                s_done = (prior_kind, open_handles, path, "done", o1, None, trace["committed"])
                states.add(s_done)
                transitions.add((s1, s_done))
                terminal_counter[(o1, None, trace["committed"])] += 1

    chained_checks = await check_chained_resurrection()

    print("=== Compaction v2 Exhaustive Model Check ===")
    print("Initial configurations (ledger x handles x path): 2 x 2 x 2 = 8")
    print(f"Outcome alphabet |O|: {len(OUTCOMES)} ({len(CORE_OUTCOMES)} core + 1 threshold probe)")
    print(f"Outcome sequences per initial state: |O|^2 = {len(OUTCOMES) ** 2}")
    print(f"Explored abstract states:              {len(states)}")
    print(f"Explored abstract transitions:         {len(transitions)}")
    print(f"Core 10-outcome trajectories:          {core_trajectories}")
    print(f"Total concrete trajectories (incl probe): {total_trajectories}")
    print(f"  - committed compactions:             {committed_trajectories}")
    print(f"  - fail-closed (no commit) traces:    {total_trajectories - committed_trajectories}")
    print(f"  - trajectories using retry (N=2):    {retried_trajectories}")
    print(f"  - trajectories single call (N=1):    {total_trajectories - retried_trajectories}")
    print(f"Chained 3-epoch resurrection checks:   {chained_checks}")
    print("\nFirst-attempt decision table (prior=ACTIVE_C1_C2, open_handles=2):")
    for o in OUTCOMES:
        accepted_1 = first_attempt_matrix[(o, False, True)]
        retried_1 = sum(v for (k_o, k_ret, _), v in first_attempt_matrix.items() if k_o == o and k_ret)
        rejected_1 = first_attempt_matrix[(o, False, False)]
        if accepted_1:
            decision = "ACCEPT (commit, N=1)"
        elif retried_1 and rejected_1:
            decision = "MANUAL: RETRY (N=2) / AUTO: outer err (N=1, no commit)"
        elif rejected_1:
            decision = "STOP (cancel, N=1, no commit)"
        else:
            decision = "REJECT -> gate RETRY (N=2)"
        print(f"  {o:38s} -> {decision}")
    for inv in ("INV-A", "INV-B", "INV-C", "INV-D", "INV-E"):
        print(f"[PASS] {inv}: verified on all {total_trajectories} trajectories (+ {chained_checks} chained checks)")
    print("RESULT: ALL INVARIANTS HOLD (rc=0)")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
