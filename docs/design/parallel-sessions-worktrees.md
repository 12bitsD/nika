# Parallel Specialist Sessions & Per-Card Coder Worktrees

## Problem

Worker specialists (`coder`, `doc_research`, `eval`, `top_talent`) currently share a single global FIFO queue (`spec:<specialist>` in `src/nika/run_queue.py`, enforced by `tasks_running_specialist_idx` in `src/nika/db.py`). A `coder` or `doc_research` task running on Card A blocks the same role on Card B even when the cards work on unrelated repositories or read-only research, making multi-card work feel serial.

## Goals

1. Every `(thread_key, specialist)` resident session runs independently: one active turn per session, parallel across cards.
2. Within a single specialist session, queued human `ingress` turns still take priority over queued background `dispatch` turns; running turns finish before queued turns start (steer semantics unchanged).
3. `coder` sessions on a card whose workspace is a Git repository edit inside a per-card Git worktree instead of the shared main checkout, so parallel cards never clobber each other's files or uncommitted WIP.
4. Changes made in a card worktree are inspectable (branch + diffstat) and can be merged back into the main checkout explicitly and safely, never via destructive `git reset` or forced overwrites of dirty files.

## Non-Goals

- No Docker/VM sandboxing (host `bash` remains host `bash`).
- No silent auto-merge into the user's main checkout without an explicit apply/merge action.
- No per-turn throwaway worktrees for `coder`: a card keeps one persistent worktree across turns so follow-up requests in the same conversation continue where the previous turn left off.

## Design

### 1. Per-session scheduling

- `RunQueue` keys non-`consult` tasks by `sess:<session_id>` (same as `main` today). `consult` tasks continue to run independently (`task:<task_id>` or equivalent existing behavior).
- Replace `tasks_running_specialist_idx` with the existing `tasks_running_session_idx` (`ON tasks(session_id) WHERE status = 'running'`). Keep a DB migration step that drops `tasks_running_specialist_idx` on existing databases.
- Dequeue per `session_id` using `get_next_queued_session_task(session_id)` (human `ingress` first, then FIFO).
- Update `team_ctl(action="roster" | "queue")`, `message_context.py` queue previews, HTTP presence/queue APIs, `queue_bar.js`, and `_specialist_busy_elsewhere` in `scheduler.py` so "busy" means **this card's session is busy**, not "some card somewhere is using this specialist".
- Wiki mutations remain serialized by the existing `wiki_git_lock`.

### 2. Per-card `coder` worktree

- Managed under `<home_dir>/worktrees/<repo_slug>-<thread_hash>` on branch `nika/<repo_slug>-<thread_hash>`.
- Provisioned lazily when a `coder` task runs on a thread whose resolved `thread.workspace` is a non-bare Git working tree (skip if already inside the managed worktree, if no workspace is bound, or if Git is unavailable; fall back gracefully with a one-line note).
- Local environment bootstrap:
  - If `<main_checkout>/.venv` exists (directory or symlink), symlink it into the worktree.
  - Copy `.env` / `.env.*` (excluding `.venv`) and any gitignored relative file globs listed in `<main_checkout>/.worktreeinclude` (files up to 1 MiB each, max 32 files, never overwriting existing files, refusing path traversal).
- Prompt & tool integration:
  - Prepend a compact `[WorktreeContext]` block to `coder` turns with an active worktree: main checkout path, worktree path, branch, and instruction to edit/run commands inside the worktree.
  - `write`/`edit` by that `coder` session into the main checkout root are rejected with an actionable message pointing to the worktree path; writes inside the worktree and scratch remain allowed (add `<home_dir>/worktrees` to writable scratch roots).
  - Local `bash` with empty `cwd` in that `coder` session defaults to the worktree root instead of the daemon process cwd.

### 3. Inspect & merge back

- Add a `worktree_ctl` tool (granted to `main` and `coder`):
  - `status`: show worktree path, branch, base ref, dirty files, and diffstat against the base branch.
  - `apply`: commit any dirty worktree changes on the card branch if needed (or apply the diff), then merge into the main checkout's current branch **only if** none of the touched files are dirty in the main checkout; abort cleanly on conflict and report it.
  - `discard`: remove a clean worktree (or with `force=true` after explicit caller request) and delete its `nika/*` branch.
- Append a short `[worktree: branch=... path=...]` footer to `coder` completion events when the worktree diverges from its base.

## Acceptance

- Two cards can run `coder` (or `doc_research`/`eval`/`top_talent`) turns concurrently without waiting on each other; the same session still serializes turns and prioritizes human messages.
- Two `coder` sessions bound to the same Git repository edit separate worktrees; `write`/`edit` into the main checkout is blocked with a redirect to the card's worktree.
- `.venv` symlink and `.env` / `.worktreeinclude` bootstrap work without copying huge directories or traversing outside the repo.
- `worktree_ctl(status|apply|discard)` reports state accurately, refuses to overwrite dirty conflicting files in the main checkout, and cleans up worktrees safely.
- `pytest`, `ruff check`, and `mypy` pass on changed modules and new tests; `CONTEXT.md` / ADR updated to reflect per-session queues.
