# nika context

This file defines `nika`'s product vocabulary. Execution terms (`AgentLoop`, `Turn`, `Step`, `Attempt`, `WriterLease`, `SurfaceOp`, `ToolOutcome`) are canonically defined in [nextloop CONTEXT](https://github.com/12bitsD/nextloop/blob/main/CONTEXT.md).

## Harness & Routing

| Term | Definition |
|---|---|
| Unified Internal Envelope | Single ingress shape with core fields `{event_id, source, thread_key, prompt, reply_target}` plus optional actor/speaker identity, attachments, requested specialist, and requested workspace. Thin adapters translate Feishu, Web, cron, Pocket, and MCP traffic to/from it. |
| Nika Ledger | `NikaLedger` (`src/nika/db.py`) owns seven Nika tables in WAL-mode `nika.db`: `ingress_events`, `threads`, `tasks`, `output_events`, `schedules`, `usage_stats`, and the FTS5 virtual table `trace_search_fts`. Nextloop-owned event tables remain untouched. |
| Deterministic Scheduler | Pure-code glue (`src/nika/scheduler.py`) owning dedup, thread binding, task stages, and specialist execution—never inferring routing state from free-form model text. Task states are `queued`, `running`, `need_decision`, `blocked`, `interrupted`, `done`, and `failed`. |
| Specialist Config Pack & Route | A read-only `specialists/*/pack.toml` bundle supplies the default prompt, Skills, and tool allowlist for `main`, `top_talent`, `coder`, `doc_research`, or `eval`. A `[specialists.<name>]` route in `~/.nika/config.toml` can override the model alias, registered-tool allowlist, Sandbox Profile, and MCP allowlist; model selection and fallback are resolved by `RoutingModelProvider`. |
| 1-hop Thread Binding | Mapping `thread_key` → specialist Task Session so follow-ups in the same Feishu thread/comment or Web conversation reach that specialist directly without re-entering `main`. |
| `consult_peer` (`depth=1`) | Blind artifact-only peer review tool; the scheduler rejects nested calls (`depth >= 1`) and self-review, while tool allowlists and module guards make the review read-only. |
| Tool Definition Compaction | Pruning self-explanatory tool parameter descriptions while keeping constraints the model cannot infer on its own (units, formats, defaults, action qualifiers). Applies only to tool schemas—distinct from conversation history compaction. _Avoid_: Lean. |
| Tool Disclosure | On-demand expansion of a deferred tool's parameter fields at call time: the top-level tool list stays fixed and minimal (`name` + short keyword-rich description + optional `refer`); empty/`refer`/missing-required calls return fields inline as normal results, complete calls are type-checked across the batch before execution, and successful results carry a once-per-session hint for unfilled optional parameters. |
| Compact Full vs Pinned Deferred | The two tool-presentation strategies: **Compact Full** sends compacted full schemas in one step when a role's visible catalog is small; **Pinned Deferred** keeps high-frequency core tools (`read`/`write`/`edit`/`grep`/`bash`) and user-pinned tools eager while deferring the rest via Tool Disclosure when the catalog is large. |
| `tool_manage` & Role Tool Grants | Self-service tool management (`ls` / `grant` / `revoke` / `pin` / `unpin`) persisted per role and applied to new session scopes. Tools registered without a role are hidden from every role until granted; `pin` keeps high-frequency tool schemas eager. |
| OutputEvent & SSE Resume | Ordered progress, text, attachment, decision, state-sync, final, and error events persisted in `output_events`. The Starlette ASGI app replays them for Web/PWA history and SSE using `Last-Event-ID` (or `after_seq`), with heartbeat pings. |
| Pocket Silent Boundary | Scheduled Pocket tasks write results back to Pocket via one-time `callback_token` and stay off Feishu unless a reminder was requested or the run fails / locks / needs a decision. |

## Memory & Knowledge

| Term | Definition |
|---|---|
| Frozen System Prefix | A byte-stable per-Session prompt assembled once by `FrozenPrefixAssembler` in strict order: `specialists/_shared/RED_LINES.md` → `~/.nika/memory/roles/<specialist>.md` → `~/.nika/memory/MEMORY.md` (capped at 200 lines). It is cached per `session_id`; edits affect new Sessions, not active ones. Containment, symlink checks, the 200-line cap, and protected-path write guards are enforced in code rather than by filesystem permission bits. |
| One-layer Memory | The single private Git-backed memory layer at `~/.nika/memory/`, containing global `MEMORY.md`, per-specialist `roles/*.md`, and optional topics/log data. Two-stage Dreaming evolves it with injection guards, a 200-line global-memory cap, and auditable Git commits. |
| Wiki Registry | Config-driven mounting of existing Git repositories such as `0h` and `WorkWiki` through `[wiki.<name>]`; additional repositories need configuration, not a new schema or code fork. Each entry carries its own scope, protocol, hooks, write boundary, validators, and Git receipts. |
| Progressive Wiki Disclosure | The Registry tool sequence `wiki_locate` → `wiki_read` → `wiki_propose_or_write`: locate compact metadata and H2 outlines, read the selected page/section, then propose or write within the repository's rules. |
| H2-TOC Search | Wiki search output combining repository/path, native frontmatter, Markdown `## H2` headings with line locations/ranges, and focused snippets for single-hop read targeting. |
| Git Receipt | Single-line footer such as `📝 Wiki: <repo>:<path> · rev <short_sha>` returned after a Registry write commits to a mounted Git repository, enabling audit and `git revert`. |
| Cross-entry SQLite Recall | `session_ctl(action="recent" \| "inspect")` reads recent Session surface snippets from SQLite; `search_trace` performs full-text search over Nika's independent `trace_search_fts` index across Feishu, Web, and other sources. |
| Protected Behavior Paths | Writes to `AGENTS.md`, `CLAUDE.md`, `skills/**`, `specialists/**`, and `.git/**` are rejected by `workspace.resolve_write_path`; this code-enforced guard replaces reliance on read-only permission bits. |

## Product capabilities & UX

| Term | Definition |
|---|---|
| `Comment-as-Anchor` | Feishu ingress mechanism that supplies the commented document passage and surrounding context to the task before document editing. |
| Single Live Status Card | One Feishu CardKit 2.0 card per active task patched in place for progress, WorkingContext, stop/decide controls, and final delivery; state sync is shared with Web/PWA. |
| Deep Tool Catalog | Declared built-ins cover workspace tools (`read`, `write`, `edit`, `grep`, `bash`), sandbox execution (`sandbox_bash`, `git_host_push`), knowledge (`wiki`, `wiki_locate`, `wiki_read`, `wiki_propose_or_write`, `search_trace`), Feishu (`feishu_doc`, `lark_read`, `lark_full`), and operations (`pocket`, `session_ctl`, `schedule_ctl`), plus `dispatch_task`, `report_task`, and `consult_peer`. Runtime exposure is filtered by registration and per-specialist allowlists; Skills, Yomi dynamic tools, and MCP can add more. |
| ExecBackend Sandbox | Pluggable execution boundary selected per specialist profile: `none`, Colima-backed `docker_persistent` / `docker_ephemeral`, approval-gated `host_approved`, or the reserved `device_link`. `sandbox_bash` executes through the selected backend; `git_host_push` keeps SSH credentials on the host and requires owner approval. Colima bind mounts must remain under `$HOME` and respect denied host paths. |
| Step Pacing Watermark | A nextloop-engine feature, not a `src/nika` implementation: `nextloop/contracts.py` sets `pacing_step_interval=15` by default, and `nextloop/events/outcome.py` (`settle_outcomes`) appends a deterministic convergence hint when the Step is a positive multiple of that interval. The nextloop driver supplies the configured interval. |

## Module map

The canonical target layout keeps each deep module behind a small interface. Compatibility re-exports are transition mechanisms, not alternate ownership locations.

| Area | Canonical paths and ownership |
|---|---|
| Command surface | `src/nika/cli.py` is limited to argparse, dispatch, `main` / `run_cli`, and explicit compatibility re-exports. `daemon/command.py` adapts serve arguments to `ServeSpec`; `daemon/assembly.py` owns `ALL_DECLARED_TOOLS`; `ops.py` owns operations commands and path resolution; `export.py` owns trajectory export and redaction. |
| Daemon | `src/nika/daemon/__init__.py` exposes the serve contract; `command.py` owns the CLI serve composition adapter; `assembly.py` wires configured runtime dependencies; `lifecycle.py` owns boot/shutdown/SIGHUP and grace-drain; `maintenance.py` owns maintenance and Dreaming construction. |
| Persistence | `src/nika/db.py` owns `SCHEMA_SQL` and `NikaLedger`; `ledger_records.py` owns typed records, schema/approval constants, row decoders, and `ReplyTarget` codecs. |
| Scheduling & delivery | `src/nika/scheduler.py` owns deterministic scheduling and recovery; `delivery.py` owns `SchedulerDeps`, delivery, and recovery summaries; `orchestration.py` owns reporting, atomic handoff, and blind consults. |
| HTTP & ingress | `src/nika/http_app.py` owns ASGI routes, SSE, and server lifecycle; `webhook_ingress.py` owns bounded readers, Feishu verification, and Feishu/Pocket payload parsing. `events.py` and `web_ui.py` retain event streaming and static UI ownership. |
| Workspace & shell safety | `src/nika/workspace.py` owns path containment, file tools, and bounded execution. `shell_guard/__init__.py` exposes host-bash validation; `policy.py`, `parser.py`, and `rules.py` own schemas/constants, parsing, and command/path rules respectively. `sandbox.py` owns ExecBackend isolation. |
| Live evaluation | `src/nika/eval/runner.py` owns provider settings, judging, result classification, and retries; `stage1.py` through `stage4.py` own the live suites; `fixtures.py` owns shared contract fixtures; `scripts/eval.py` is the Stage 0–4 entrypoint. |
| Tests | Seven domain suites cover foundation/config, ledger/export, scheduler/delivery, tools/wiki, shell-guard/sandbox, channels/HTTP, and memory/dreaming/ops. `tests/conftest.py` owns the autouse background-task and child-process leak check; `tests/support.py` owns shared test-only builders and contract doubles. |
| Domain modules | Contracts/configuration (`contracts.py`, `config.py`), model routing (`models.py`), tool runtime (`tools.py`), channel adapters (`feishu*.py`, `lark_tools.py`, `pocket.py`), knowledge/memory (`wiki*.py`, `memory_prefix.py`, `dreaming.py`, `sessions.py`, `trace_tools.py`, `schedules.py`), and runtime support (`attachments.py`, `extensions.py`, `mcp_bridge.py`, `packs.py`, `auth.py`) remain separate top-level modules. |

Wave 2 removes the legacy `testing.py`, `eval_runner.py`, and `eval_suites_s3.py` shims. Test helpers live in `tests/support.py`, imports target canonical modules, and the source-portability regression reads `eval/stage3.py` directly.
