"""Pure Watch lifecycle state machine shared by WatchRunner, ledger, and BFS proofs.

States: planning, sleeping, waiting_event, active, need_decision, paused,
done, failed. Terminal-for-auto-wake states: paused, done, failed (resume or
human decision is required to leave them). Single-flight lease + dirty bit
coalesce bursts into at most one immediate follow-up wake after settle.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

TERMINAL_WATCH_STATES = frozenset({"paused", "done", "failed"})
WAKEABLE_WATCH_STATES = frozenset({"planning", "sleeping", "waiting_event"})
MAX_CONSECUTIVE_FAILURES = 3


@dataclass(frozen=True)
class WatchSnapshot:
    """Minimal state projection needed to decide a Watch transition."""

    state: str
    dirty: bool = False
    lease: str = "none"  # none | running | need_decision | done
    until_true: bool = False
    fails: int = 0
    has_timer: bool = True
    schedule_kind: str = ""  # "" (watch) | "once" | "cron"
    budget_exhausted: bool = False
    has_woken: bool = False


@dataclass(frozen=True)
class WatchTransition:
    """Next snapshot plus side-effect intents for the ledger/scheduler."""

    snap: WatchSnapshot
    wake: bool = False
    release_lease: bool = False
    notice: str = ""  # "" | "done" | "failed" | "budget"


def _idle_state(snap: WatchSnapshot) -> str:
    return "sleeping" if snap.has_timer else "waiting_event"


def _after_turn_end(snap: WatchSnapshot, *, fails: int) -> WatchTransition:
    base = replace(snap, fails=fails, lease="none")
    if fails >= MAX_CONSECUTIVE_FAILURES:
        return WatchTransition(
            replace(base, state="failed", dirty=False),
            release_lease=True,
            notice="failed",
        )
    once_pending = snap.schedule_kind == "once" and not snap.has_woken
    if snap.dirty and snap.budget_exhausted:
        return WatchTransition(
            replace(base, state="need_decision", dirty=True),
            release_lease=True,
            notice="budget",
        )
    if snap.dirty and (snap.schedule_kind != "once" or once_pending):
        return WatchTransition(
            replace(base, state=_idle_state(base), dirty=False),
            wake=True,
            release_lease=True,
        )
    if snap.schedule_kind == "once":
        return WatchTransition(
            replace(base, state="done", dirty=False),
            release_lease=True,
        )
    if snap.until_true:
        return WatchTransition(
            replace(base, state="done", dirty=False),
            release_lease=True,
            notice="done",
        )
    return WatchTransition(
        replace(base, state=_idle_state(base), dirty=False),
        release_lease=True,
    )


def step_watch(snap: WatchSnapshot, event: str) -> WatchTransition:
    """Advance one Watch transition; total over all (snapshot, event) pairs."""
    state = snap.state
    if event == "event_dup":
        return WatchTransition(snap)
    if event in ("timer_tick", "event_new"):
        if state in TERMINAL_WATCH_STATES or state == "planning":
            return WatchTransition(snap)
        if state in ("active", "need_decision"):
            return WatchTransition(replace(snap, dirty=True))
        if event == "timer_tick" and state != "sleeping":
            return WatchTransition(snap)
        if snap.budget_exhausted:
            return WatchTransition(
                replace(snap, state="need_decision"), notice="budget"
            )
        return WatchTransition(snap, wake=True)
    if event == "claim_wake":
        if state in WAKEABLE_WATCH_STATES and snap.budget_exhausted:
            return WatchTransition(
                replace(snap, state="need_decision"), notice="budget"
            )
        if state in WAKEABLE_WATCH_STATES and snap.lease in ("none", "done"):
            claimed = "done" if snap.schedule_kind == "once" else "active"
            return WatchTransition(
                replace(
                    snap,
                    state=claimed,
                    dirty=False,
                    lease="running",
                    has_woken=True,
                )
            )
        if state not in TERMINAL_WATCH_STATES:
            return WatchTransition(replace(snap, dirty=True))
        return WatchTransition(snap)
    if event == "settle_need_decision":
        if state != "active" and snap.lease != "running":
            return WatchTransition(snap)
        return WatchTransition(
            replace(snap, state="need_decision", lease="need_decision")
        )
    if event in ("settle_done", "settle_failed"):
        if state != "active" and snap.lease not in ("running", "done"):
            return WatchTransition(snap)
        fails = (
            0
            if event == "settle_done"
            else min(MAX_CONSECUTIVE_FAILURES, snap.fails + 1)
        )
        return _after_turn_end(snap, fails=fails)
    if event == "evaluate_until":
        if state in TERMINAL_WATCH_STATES or not snap.until_true:
            return WatchTransition(snap)
        return WatchTransition(
            replace(snap, state="done", dirty=False, lease="none"),
            release_lease=True,
            notice="done",
        )
    if event == "human_decide":
        if state != "need_decision":
            return WatchTransition(snap)
        resumed = "done" if snap.schedule_kind == "once" else "active"
        return WatchTransition(replace(snap, state=resumed, lease="running"))
    if event == "pause":
        if state in ("done", "failed", "paused"):
            return WatchTransition(snap)
        return WatchTransition(
            replace(snap, state="paused", lease="none"), release_lease=True
        )
    if event == "resume":
        if state not in TERMINAL_WATCH_STATES | {"need_decision"}:
            return WatchTransition(snap)
        nxt = replace(
            snap,
            state="sleeping",
            fails=0,
            lease="none",
            budget_exhausted=False,
        )
        return WatchTransition(nxt, wake=True, release_lease=True)
    if event == "rollback_wake":
        if snap.lease != "running":
            return WatchTransition(snap)
        return WatchTransition(
            replace(snap, state=_idle_state(snap), lease="none", dirty=False),
            release_lease=True,
        )
    if event in ("orphan_lease", "boot_recover"):
        if state == "active" and snap.lease in ("none", "done"):
            return _after_turn_end(snap, fails=snap.fails)
        if state == "need_decision" and snap.lease == "done":
            return WatchTransition(
                replace(snap, state=_idle_state(snap), lease="none"),
                release_lease=True,
            )
        return WatchTransition(snap)
    raise ValueError(f"unknown watch transition: {event}")
