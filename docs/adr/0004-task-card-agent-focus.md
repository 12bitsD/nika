# ADR-0004: Task-Card Resident Specialist Sessions & Orchestrate Dispatch

- Status: Accepted (2026-12-01); busy-queue & tool naming evolved by [ADR-0005](0005-specialist-message-queue.md)
- Supersedes / extends: [ADR-0002](0002-single-agent-loop.md) single-owner thread routing

## Context

Originally, `dispatch_task` concluded `main`'s turn immediately and bound the thread to the dispatched specialist (1-hop handoff). This meant `main` never saw the specialist's result and could not review or reject subpar work, and every follow-up minted a fresh `session_id` with only a 6-surface-message bootstrap. Users also lacked a deterministic way to switch between talking to `main` and talking directly to a specialist within one task.

## Decision

1. **Task card as the multi-agent container:** One task card (`thread_key` in Feishu / Web conversation) owns a set of resident specialist sessions.
2. **Resident `session_id`, append-only `tasks` runs (Schema v5):** What stays resident across a task card is the specialist's `session_id` (resolved from the latest non-`consult` task for `(thread_key, specialist)`), not a mutated `tasks` row. Schema v5 drops the global `UNIQUE(session_id)` constraint on `tasks` (transactional table rebuild, mirroring v2) and adds a partial unique index `tasks_running_session_idx ON tasks(session_id) WHERE status = 'running'`. Every dispatch, follow-up, rejection, or direct message appends a **new `tasks` row** pointing to the same resident `session_id`, so each run keeps its own `prompt`, `origin_event_id`, `kind`, `reply_target`, and FTS entry (`trace_search_fts.task_id`), while nextloop natively loads full session history and `FrozenPrefixAssembler` KV-cache prefixes.
3. **Single orchestrate model & busy policy:** Legacy 1-hop `handoff` dispatch mode and `[runtime] dispatch_mode` were removed after side-by-side validation; orchestrate is the only dispatch model:
   - `dispatch_task(..., mode="queue"|"steer")` runs on a per-session serial queue (`RunQueue` in `src/nika/run_queue.py`). `queue` (default) waits for any active run on that session before starting the next Turn; `steer` injects into the currently running Turn. `main` waits synchronously and receives `[<specialist> report: <status>] <summary>`.
   - Child delivery emits `OutputEvent(kind="agent_report")` instead of an external final message (and streams progress onto the parent's Feishu card without finalizing it; only the card owner finalizes the shared card, surfacing any pending child `need_decision` as approval buttons); `main` retains thread ownership, reviews the report, and delivers the final answer. Focus restoration uses compare-and-set so manual switches and in-flight handoffs are never clobbered.
4. **Explicit focus switching & peer transfer:** `threads.focus_specialist` determines who receives card input. Users switch via `ControlAction(action="switch", target=...)` (Feishu card buttons / Web `AgentBar` / `/agent`); specialists transfer conversation focus via `report_task(status="handoff", target=...)` (omitting `target` returns to `main`'s resident session; `main` must pass an explicit non-`main` `target`; capped at 1 handoff per origin event).
5. **Synchronous first:** No background multi-agent mailbox/wake-up queue in v1. `main` waits for the child; user messages to either `main` or the running child are delivered via nextloop `steer()`.

## Consequences

- `main` can genuinely enforce quality gates on `coder` / `doc_research` / `eval` / `top_talent`.
- Multi-turn follow-ups within a task card retain full session context.
- Legacy `handoff` dispatch mode, cross-session surface hydration, and SIGHUP deferred mode switching were removed; `[runtime] dispatch_mode` in TOML configs is rejected with a config error.
- Parallel specialist execution + asynchronous `main` wake-up remains a future extension once the synchronous UX is validated in real usage.
