# ADR-0005: Specialist Message Queue & Sender-Tagged Turn Envelope

- Status: Accepted (2026-12-09)
- Supersedes / extends: ADR-0004 (Task-Card Resident Specialist Sessions & Orchestrate Dispatch) busy policy (`dispatch_task(mode="queue"|"steer")`)

## Context

ADR-0004 gave each `(thread_key, specialist)` its own resident session and per-session `RunQueue`. In real use this made inter-agent communication feel like throwing work orders over a wall:

1. **Specialists could not tell who was speaking.** `_drain_initial_prompt` only injected `[RuntimeContext: role=... | source=...]`, identical for direct user chat, background `dispatch_task`, and `handoff`. Specialists had to guess from prose whether to reply in IM prose or call `report_task(done)`.
2. **The same specialist ran in parallel across cards.** `coder` on Card A and `coder` on Card B were separate sessions with separate runners, so two `coder` turns could edit the same workspace concurrently, and there was no single "finish yours, then mine" conversation queue.
3. **`mode="steer"` was misleading.** `_dispatch_locks[(thread_key, specialist)]` was held across `wait_settled`, so a second `dispatch_task` to the same specialist blocked on the lock until the first finished—meaning `steer` almost never steered a dispatched turn and silently degraded to `queue`.

## Decision

1. **One worker specialist, one message at a time (global FIFO queue).** `RunQueue` keys runners by `spec:<specialist>` for non-`consult` tasks on worker specialists (`coder`, `doc_research`, `eval`, `top_talent`), backed by `get_next_queued_specialist_task` and a partial unique index `tasks_running_specialist_idx ON tasks(specialist) WHERE status = 'running' AND kind != 'consult' AND specialist != 'main'`. Resident `session_id`s remain per `(thread_key, specialist)` so conversation history never leaks across cards.
2. **`message_peer` replaces `dispatch_task`; agent messages always queue.** `message_peer(specialist, message, files=..., constraints=..., acceptance=...)` appends a task to the target specialist's queue immediately (no long-held dispatch lock) and awaits its own settlement. The `mode` parameter and `_steer_running_specialist` are removed.
3. **`main` and `consult_peer` stay off the global worker queue.** `main` runs per session (`sess:<session_id>`) so one card waiting on a long `coder` run never freezes `main` in other cards. Blind `consult_peer` runs in its isolated depth=1 session so read-only reviews stay fast and cannot form circular waits with a worker specialist that invoked them. Only `main` may initiate `message_peer`, keeping the call graph acyclic (no A-waits-for-B-while-B-waits-for-A deadlocks on serial queues).
4. **Explicit sender tagging and dynamic queue awareness.** Every turn prepends `[MessageContext]` (`from`, `reply_to`, `queue` preview) outside the Frozen System Prefix, using only `custom_title` or neutral `thread_key` (never auto-titles derived from user prompts) so `main`'s user messages never leak into specialist context. When messages are waiting or the session switches between Agent and user senders, `[QueueReminder]` reminds the specialist to handle only the current item, keep Agent collaboration (`report_task` with facts/receipts) distinct from 牢大 direct chat (plain reply), and avoid mixing queued requests. Human user steers remain available and are prefixed with `[来自 牢大（本人插话，优先响应）]`.
5. **Queue visibility.** `team_ctl(action="roster" | "queue")` exposes each specialist's active item and waiting list; `task_started` / `state_sync(queued)` carry `sender` and `queue_position`, and Web origin badges read `来自 main` / `来自 main · 盲审` / `转交自 ...` instead of `派单`.

## Amendment (Hard-Bench Gap Closure)

Adversarial multi-card benchmarking (`peer_comm_hard`) exposed four practical efficiency gaps in the initial serial-queue design, now closed:

1. **Head-of-line blocking:** `message_peer(wait=False)` enqueues asynchronously, returns `[queued task_id=... | queue_position=N]` immediately, and wakes `main` when the child settles (steering a running `main` turn, or appending a `peer_reply_<task_id>` turn on `main`'s resident session; `main` is always an external-delivering speaker, never a silent child).
2. **Stale work cancellation & precise rollback:** `cancel_task_id` atomically marks a `queued` task on the same card `FAILED` so `RunQueue` skips it without executing, or cancels the active session if that same-card task is already `running`. For running cancellations, `FileWriteJournal` (`src/nika/write_journal.py`, shared via `NikaToolRuntime.write_journal`) captures first-touch `write`/`edit` backups per `task_id` and restores them inside `RunQueue._run_one`'s `finally`—after the old turn exits and before the next queued task starts. Files whose post-cancel hash differs from the task's last write (external edits) are left untouched and logged as conflicts; raw `bash` side-effect writes are outside tool-level rollback. Never uses `git reset`, keeping user WIP safe.
3. **Human latency behind background queues:** `get_next_queued_specialist_task` / `list_specialist_queue` prioritize queued human `ingress` tasks over queued background `dispatch` tasks (without preempting a running turn).
4. **Blindness to boss steers:** Child reports extract user steers from turn events and append `[user_intervention: ...]`, forbidding `main` from bouncing a specialist for following the user's narrowed scope.
5. **Async reply visibility & hard benchmarks:** Web origin badges render `来自 <specialist> · 异步回包` for `peer_reply` wake-ups. `peer_comm_hard` (H1–H5) and `real_repo_bench` (RREAL_01–06 on isolated snapshots of Pocket, agent4novel, and nika-bot HEAD with monotonic SLA probes) validate non-blocking latency, stale-task supersede, cross-card isolation, and real test execution.

## Amendment (Real-Repo Timed Benchmark Findings)

Running `real_repo_bench` against Pocket, agent4novel, and nika-bot HEAD snapshots exposed three practical efficiency bottlenecks that synthetic benchmarks missed:

1. **Acceptance-scope discipline vs. monorepo CI starvation:** Project `AGENTS.md` files often mandate full CI (`npm test`, `npm run check`, DB-backed pytest). When a serial worker ran those unrequested suites (including 300s timeouts on unavailable Docker Postgres) after already passing the caller's explicit acceptance command, it occupied `coder` for ~790s and starved queued hotfixes. `coder`/`eval` packs now treat an explicit caller `acceptance` as the verification boundary: pass that scope plus directly related unit tests, report unrun full CI as a one-line blind spot, and never retry full-repo timeouts.
2. **Scoped `AGENTS.md` reading:** Forcing *every* turn (including `main` read-only FAQs and quick `eval` reviews) to read target-project `AGENTS.md` pulled agents into nested skill/checklist docs (+8–10 steps per turn). `SYSTEM.md` now scopes mandatory project-`AGENTS.md` reading to code-editing turns; read-only Q&A stays 1-hop.
3. **Register calibration & exact turn attribution:** Peer `report_task` engineering receipts (target ≤350 chars, judge cap 420) are scored separately from user-facing IM replies (≤260 chars). The comm harness reads `store.load_recovery` (`INPUT_ACCEPTED.input_id`) rather than `load_surface` so queued-then-cancelled tasks (`turn=-1`, zero writes) never inherit tool traces from a subsequent task on the same resident session.

## Consequences

- Concurrent edits to the same workspace by two turns of the same worker specialist are eliminated; cross-card requests wait their turn in arrival order.
- Specialists deterministically know whether to call `report_task(done)` or reply directly to the user, even when a session alternates between `main` messages and direct user chat.
- A busy specialist delays subsequent work on that role across cards (by design); unrelated specialists and `main` remain parallel.
