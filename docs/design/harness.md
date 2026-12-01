# Nika Harness: Deterministic Scheduler, Specialist Pool, and Ecosystem Adapters

Status: **Accepted personal superagent harness baseline (2026-11-24)**. Extends [ADR-0002](../adr/0002-single-agent-loop.md) from a single-agent Feishu bot into a multi-channel, `1 main + 4 specialists` personal bot framework.

## 1. Four-layer architecture

```text
[External Ingress]  Feishu (DM / Thread / Doc Comment) · Pocket (/webhooks/pocket) · Future Apps
                     │ Thin channel adapters (FeishuAdapter / PocketAdapter)
                     ▼ Unified internal envelope {event_id, source, thread_key, prompt, reply_target}
[Scheduler]          Pure-code deterministic router + nika.db (WAL, shared with nextloop)
                     ingress_events (dedup) · threads (1-hop binding) · tasks (state + depth lock)
                     │ start Turn                         ▲ dispatch_task / report_task / consult_peer
                     ▼                                    │
[Execution]          nextloop AgentLoop (incl. context projection/compaction) + SQLiteEventStore
                     mounted with read-only Specialist Config Packs (1 main + 4 specialists)
                     │ Tool Calls (parallel read / exclusive write barriers)
                     ▼
[Capabilities]       ① Native tools (Dual-Wiki, local FS, Pocket RPC, internal orchestration)
                     ② MCP / HTTP plugins (Feishu Docs, third-party MCP servers)
                     ③ Device Link bridge (`device_link`, `device_transfer`, `bash(device=...)`)
```

A sidecar, physically separate **RSI repository** evaluates failure trajectories offline and evolves Specialist Config Packs; it never runs inside the online Turn loop.

## 2. One internal envelope, thin external adapters

Nika's core speaks **one** internal ingress format; each external app keeps its own native protocol at the edge:

```json
{
  "event_id": "feishu:om_... | pocket:<delivery_id>",
  "source": "feishu | pocket",
  "thread_key": "feishu:dm:<chat_id> | feishu:thread:<id> | feishu:comment:<doc>:<id> | pocket:delivery:<id>",
  "prompt": "...",
  "reply_target": {"kind": "feishu_card" | "pocket_callback", "...": "..."}
}
```

- **`FeishuAdapter`** (unchanged from [proactive-and-feishu.md](proactive-and-feishu.md)): `allowlist(open_id)`, `Comment-as-Anchor` (±2 paragraphs), isolated Sessions per DM / Thread / Comment, and one Single Live Status Card patched in place.
- **`PocketAdapter` (inbound scheduled tasks):**
  - Receives Pocket's native `POST /webhooks/pocket` (Bearer secret, unique `delivery_id`, `prompt`, `result_callback_url`, one-time `callback_token`).
  - Persists `ingress_events` and immediately returns `202 Accepted` (Pocket retries with the same `delivery_id`, which dedupes cleanly).
  - On completion, posts the summary to `POST /v1/deliveries/{delivery_id}/result` using the one-time `callback_token`.
  - **Default silent boundary:** Pocket-triggered runs write back to Pocket only. Nika pings the user on Feishu DM **only** when the task explicitly asks for a Feishu reminder, or when the run fails, hits a device lock (`409 CLOUD_LOCKED`), or pauses at `need_decision`.

## 3. Single-file SQLite ledger (3 tables, zero external brokers)

For a single-user bot, Redis, Postgres, and message queues are unnecessary. Nika's scheduler shares the same WAL-mode `nika.db` file with `nextloop`:

- `nextloop` exclusively owns `session_events` (and its writer-lease/tombstone tables). Nika never alters `nextloop`'s schema.
- Nika adds exactly **3 tables**:

| Table | Primary key | Purpose |
|---|---|---|
| `ingress_events` | `event_id` | Insert-or-ignore before enqueueing; duplicate webhook deliveries are dropped deterministically. |
| `threads` | `thread_key` | Maps an entry anchor to `(session_id, bound_specialist, active_task_id)` for 1-hop direct routing on follow-ups. |
| `tasks` | `task_id` | Stage ledger (`running` / `need_decision` / `blocked` / `done` / `failed`), `reply_target_json`, and `depth` counter. |

## 4. `1 main + 4 specialists` config packs & 3 internal tools

One public Nika identity; no separate IM bot accounts per specialist.

- **Routing:** Unbound messages go to `main` (1-hop fast path for quick queries). Heavy multi-minute work is dispatched to a named specialist, binding the current `thread_key` to that specialist's Task Session (never locking the user's main DM window). Follow-ups in that thread route 1-hop directly to the bound specialist; out-of-scope requests return to `main`.
- **Persistence:** What persists long-term is the **read-only Specialist Config Pack** (System Prompt, Skills, tool allowlist—the unit of RSI evolution), not an infinite conversation. Each Task keeps a multi-turn Session until `report_task`, then the Session is recycled; cross-Task continuity flows through the dual-repo Wiki and `main`.

| Specialist | Core value | Hard boundaries |
|---|---|---|
| `main` | Chief of staff: turn fuzzy thoughts into crisp decisions, track global state, manage Pocket schedules, gatekeep dispatch | No `bash`, code edits, or remote device control (keeps DM fast and clean) |
| `top_talent` | Always Day One explorer: `0→0.1` wild PoCs, new-tech tasting, zero-prior blind testing (`clean_context`), adversarial challenger | Isolated scratch dirs / temp worktrees only; no main branch or canonical Wiki writes |
| `coder` | Pragmatic Geek engineer: `0.1→1` mergeable delivery, minimal data structures, full-lifecycle edge cases, empirical test rigor | Owns dev-box / Pod debugging; high-risk actions must pause at `need_decision` |
| `doc_research` | Researcher × minimalist editor: primary-source research, paper teardown, clutter-to-clarity docs; primary Wiki curator | No `bash` or remote execution (blocks prompt-injection via external content) |
| `eval` | Strict judge: high-discrimination Rubrics, batch failure root-cause attribution over read-only trajectories | Never edits product code or specialist configs directly |

**Internal orchestration is exactly 3 tools:**

1. `dispatch_task` (`main` only): create a Task run on the target specialist's resident session within the calling `thread_key` (`mode="queue"|"steer"`), wait for its report, and review before final delivery.
2. `report_task` (the 4 specialists; `main` only for explicit `status="handoff", target=...`): close a Task with status (`done` / `need_decision` / `blocked` / `handoff`) and summary for Outbox delivery or focus transfer.
3. `consult_peer` (`main`, `coder`, `doc_research`): blind peer review—pass only the artifact under review, never the chain-of-thought. Scheduler enforces **`depth >= 1` rejection** in code (no recursive agent-to-agent loops). Multi-reviewer debates are `main` issuing parallel `consult_peer` calls in one batch, digested silently in the background.

## 5. Outbound capability channels (including native `pocket` RPC)

All model-initiated actions flow through `NikaToolRuntime` (role visibility + specialist pack allowlist, whole-batch schema validation, `parallel` vs `exclusive` barriers):

- **Tool presentation layer (`tool_actions.py` + `tool_compact.py` + `tool_disclosure.py`, assembled by `NikaToolRuntime.present_for_session`; [ADR-0003](../adr/0003-tool-compaction-disclosure.md)):**
  - Tool definitions travel in the request's top-level `tools` field (ahead of `system` and `messages`), byte-frozen when a session scope is first created.
  - **Tool Definition Compaction** strips self-explanatory field descriptions while keeping constraint-bearing docs (units, formats, defaults, action qualifiers) and preserving instance values (`default` / `const` / `enum` / `examples`) and boolean subschemas verbatim.
  - `[runtime] tool_disclosure = "auto"` (default): below **30 visible tools** and **12 KB** compacted bytes, Nika sends **Compact Full** schemas in one step; reaching either threshold switches to **Pinned Deferred** (`read`/`write`/`edit`/`grep`/`bash` plus user-pinned tools eager, the rest exposing `name` + ≤60-char description + `refer`).
  - Deferred empty/`refer`/missing-required calls return compact field schemas inline as normal tool results without consuming protocol-correction budget (parameterless tools execute on `{}`). Complete calls (pinned or deferred) are type-checked during whole-batch `validate()` before any side effect runs; successful deferred calls append a once-per-session hint for unfilled optional parameters of the selected action.
- **Role tool grants (`tool_admin.py` — `tool_manage`):**
  - Tools registered without `roles` are hidden from every role until granted. `tool_manage` (`ls` / `grant` / `revoke` / `pin` / `unpin`, default role `main`; non-main roles may manage themselves) persists overrides atomically (`0600`, symlink-denied, fail-closed on malformed entries) in `~/.nika/tool_grants.toml` and applies them to newly created session scopes. SIGHUP reloads `[runtime] tool_disclosure` for new sessions only.
  - `TaskKind.CONSULT` sessions fail closed to `READ_ONLY` tools plus internally guarded `wiki` / `feishu_doc` / `report_task` / `consult_peer`, so granted mutating extensions cannot write during blind peer review.
- **Channel ① — Native tools:**
  - **Dual-repo Wiki (`wiki`):** Nika mounts the user's two existing Git-backed knowledge repositories directly—a **work Wiki** (`workwiki`) and a **personal Wiki** (`0h`)—with zero migration and **no third private Wiki schema**. `wiki(action="search")` runs `ripgrep` across both repos and returns matched snippets + `## H2` line ranges for targeted `read`; `upsert` / `revert` issue native Git commits / reverts per repo under `wiki_git_lock`, emitting a one-line `repo:path@short_sha` receipt.
  - **Local workspace:** `read`, `edit`, `write`, `grep`, `bash`.
  - **Pocket (`pocket(method, params)`, `main` only):** Direct HTTP `POST {POCKET_URL}/v1/rpc/{method}` with a scoped agent token—**no MCP wrapper**. Read methods (`event.list`, `todo.list`) are `parallel`; mutating methods auto-generate `request_id` and run as `exclusive`. `409 CLOUD_LOCKED` (phone-local lock) is returned verbatim to the model.
- **Channel ② — MCP / HTTP plugins:** `feishu_doc` (targeted H2 `block_replace` / `append` via `lark-cli` with `revision_id` optimistic locking—never full-document `overwrite`—plus mandatory read-back verification), filesystem extension tools (reserved built-in/orchestration names rejected), and standard third-party MCP servers configured in `nextloop`.
- **Channel ③ — Device Link (`src/nika/device_link.py`):** Wraps the standalone [`device-link`](https://github.com/12bitsD/device-link) `dl` controller binary for cross-Pod / Mac / Windows / Linux control (device naming, `alive / missed`, remote exec, `≤500MB` file transfer). `device_link` manages nodes (`ls` / `invite` / `ttl` / `rm`) and detached jobs (`job_status` / `job_logs` / `job_kill`); `device_transfer` streams `cp` / `status` / `cancel`; `bash(device="<name>", detach=?)` routes shell execution to a node (synchronous by default, killed on `timeout_seconds`). `DL_TOKEN` is injected only into `dl` child processes.

## 6. Settled operational & edge-case contracts (2026-11-24)

1. **Deployment topology (local-first):** The self-hosted Nika daemon runs as a **long-lived local macOS process** (`launchd` / CLI), reading and writing the work (`workwiki`) and personal (`0h`) Wiki repos directly on disk with zero Git-sync middleware. A single HTTPS tunnel/reverse-proxy endpoint exposes `/webhooks/feishu` and `/webhooks/pocket` to external services. Remote Pods / Mac / Windows / Linux nodes are execution targets for specialists via Device Link (`bash(device=...)` and `device_transfer`).
2. **Follow-ups on a task card:** Each specialist on a `thread_key` keeps one resident `session_id` across runs. A follow-up appends a new `tasks` row on the focused specialist's existing `session_id`, so nextloop loads full session history natively without cross-session hydration. Focus changes only via explicit switch (`ControlAction(action="switch")`) or `report_task(status="handoff", target=...)`.
3. **Stop & out-of-scope focus transfer:**
   - Scheduler intercepts `/stop` (and explicit cancel commands) at ingress by `thread_key`, marks all open card tasks failed, and cancels every active specialist session on the card—no extra LLM tool needed.
   - A specialist transfers out-of-scope requests via `report_task(status="handoff", target=...)` (default `main`); scheduler moves card focus and starts a new run on the target specialist's resident session.
4. **Pocket callback & routing edge cases:**
   - Inbound Pocket webhook payload: `{delivery_id, todo_id, agent_id, prompt, scheduled_for, result_callback_url, callback_token}` with `Authorization: Bearer <agent_secret>`, expecting `200`/`202`.
   - Result callback: `POST {result_callback_url}` with `Authorization: Bearer <callback_token>` and `{result_summary, result_payload?}`.
   - If Pocket returns `409 DELIVERY_CANCELLED` or `409 DELIVERY_EXPIRED` on callback, the adapter **silently drops the result** (no retry, no Feishu alert).
   - Pocket-triggered runs have no Feishu thread and always start on `main`.
5. **Behavior-file & workspace guards in code:** Because `git pull` resets file modes to `644`, write protection on `AGENTS.md`, `specialists/**`, and `skills/**` is enforced **in `NikaToolRuntime`, `workspace.py`, and `wiki.py`**. Host `read`/`edit`/`write`/`grep`/`bash` enforce strict path containment to the allowed workspace roots (`top_talent` is further restricted to isolated scratch/worktree roots), strip daemon credentials (`NIKA_*`, `FEISHU_*`, `POCKET_*`) from subprocess environments, and run `bash` in its own process group (`start_new_session=True`) so timeouts or `/stop` kill the entire child tree cleanly without spawning a disposable container on every command. Wiki mutations go exclusively through the `wiki` tool.
6. **Crash recovery:** On startup, after `nextloop` recovers its Sessions, the scheduler scans `tasks` for `running` rows: invokes `AgentLoop.recover()` to repair interrupted Turns and re-deliver pending `FinalMessage`s. Pocket's webhook does not carry `expires_at`, so Pocket Tasks store `expires_at = NULL` and treat callback `409 DELIVERY_EXPIRED/CANCELLED` as the authoritative expiry boundary (never guessing TTL locally).
7. **Specialist identity plumbing:** `nextloop`'s `ToolRuntime` receives only `session_id`/`turn`/`step`. Scheduler wraps each specialist's runtime in a thin **scoped read-only view** (filtering `catalog()` and enforcing the allowlist in `execute()`) and maintains an in-memory + SQLite mapping `session_id → (specialist, task_id, depth)` so `dispatch_task` / `report_task` / `consult_peer` enforce caller identity and `depth=1` deterministically.
