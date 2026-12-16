# ADR-0006: Per-Session Specialist Queues & Per-Card Coder Worktrees

- Status: Accepted
- Supersedes: ADR-0005 decision 1 (global per-specialist FIFO queue)
- Spec: `docs/design/parallel-sessions-worktrees.md`

## Context

ADR-0005 replaced ADR-0004's per-session `RunQueue` with a single global FIFO queue per worker specialist (`coder`, `doc_research`, `eval`, `top_talent`) because two `coder` sessions editing the same checkout concurrently clobbered each other's files. In practice this serialized unrelated work: a long `coder` test run or `doc_research` crawl on Card A blocked the same role on Card B even when Card B targeted a different repository or only wanted to read code. Codex CLI/Cloud, MiniMax Code, and Claude Code instead run sessions concurrently and isolate code edits with on-demand git worktrees plus explicit user-confirmed merges.

## Decision

1. **Per-session queues for every resident session.** `RunQueue` keys all non-`consult` tasks by `sess:<session_id>` (blind `consult_peer` tasks run independently as `consult:<task_id>`). The global partial unique index `tasks_running_specialist_idx` is dropped (migration v18); `tasks_running_session_idx` remains the single-runner guard per session. Within a session, queued human `ingress` turns still precede queued background `dispatch` turns, and a running turn finishes before queued turns start.
2. **Per-card persistent git worktrees for `coder`.** When a `coder` turn runs on a card whose bound `thread.workspace` is inside a non-bare Git working tree (outside Nika's managed worktree root), `WorktreeManager` lazily creates `<home_dir>/worktrees/<repo>-<thread_hash8>` on branch `nika/<repo>-<thread_hash8>` and reuses it across turns of that card. `.venv` is symlinked if present; `.env` and gitignored relative paths listed in `.worktreeinclude` are copied once (bounded, no traversal, recorded in `nika-bootstrap`).
3. **Tool-level isolation.** `coder` turns with an active worktree receive a `[WorktreeContext]` header; relative `write`/`edit`/`grep` default into the worktree; absolute `write`/`edit` into the shared main checkout are rejected with a redirect to the worktree path; local `bash` with no `cwd` defaults to the worktree.
4. **Explicit, non-destructive merge back.** `worktree_ctl(action="status" | "apply" | "discard")` inspects the worktree, merges its branch back into the main checkout via `git merge` (refusing if any touched file is dirty or the index has staged changes in the main checkout, and aborting cleanly on merge conflicts), or discards the worktree (`force=true` required when uncommitted or unmerged changes exist). `coder` completions append `[worktree: branch=... path=...]` when the worktree diverges.
5. **Presence reflects parallel execution.** Roster, queue previews, `team_ctl`, and Web presence distinguish this card's session queue (`status=queued`, per-session position) from other cards running the same role in parallel (`parallel_elsewhere`, informational only).

## Consequences

- Unrelated cards no longer block each other's specialists; multi-card work runs concurrently.
- Two `coder` cards sharing a repository edit separate worktrees; the shared main checkout is never silently overwritten.
- Non-Git workspaces (or cards without a bound workspace) fall back to the shared directory without worktree isolation; Wiki writes remain serialized by `wiki_git_lock`.
