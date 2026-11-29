# nika ↔ nextloop Adapter contract

Status: minimalist consumer integration contract (refined 2026-11-06; extended for the personal superagent harness on 2026-11-24).

## No pass-through wrappers (Deep module reuse)

`nextloop` provides the core implementations of:

- `AgentLoop` Turn/Step driver, closed 5-variant `ToolOutcome` ADT, and symmetric `parallel`/`exclusive` barrier truncation;
- `SQLiteEventStore` (with `(session_id, seq)` invariants and `surface_op` epoch watermark indexing);
- Internal context projection & compaction inside `AgentLoop` / `driver.py` (frozen messages, WorkingContext damping, and 75% preflight—there is no standalone builder class to wrap);
- `OpenAIProvider` and `AnthropicProvider` (stateless SSE streaming adapters).

`nika` **directly instantiates and reuses** those built-in `nextloop` modules instead of wrapping them in redundant pass-through classes.

## Product-side seams owned by `nika`

1. **Thin Channel Adapters (`FeishuAdapter`, `PocketAdapter`):**
   - Translate each external app's native webhook/event format into Nika's single internal envelope `{event_id, source, thread_key, prompt, reply_target}` and immediately acknowledge (`202 Accepted` for Pocket scheduled deliveries).
   - Own source-specific Outbox delivery: Feishu Single Live Status Card in-place patching, and Pocket one-time `callback_token` summary write-back (silent on Feishu by default).
2. **Deterministic Scheduler (`src/nika/scheduler.py`):**
   - Pure-code router sharing `nika.db` (WAL) with `nextloop`: `ingress_events` dedup, `threads` 1-hop specialist binding, and `tasks` stage ledger + `consult_peer` `depth=1` hard lock.
   - Mounts the selected read-only Specialist Config Pack (`main`, `top_talent`, `coder`, `doc_research`, `eval`) before invoking `AgentLoop.run` / `steer` / `cancel`.
3. **`NikaToolRuntime` (`src/nika/tools.py`, `ToolRuntime` Protocol) & tool presentation:**
   - Single composition-root entrypoint (`build_configured_serve_runtime` / `_assemble_serve_tool_runtime` in `daemon/assembly.py`) registers built-in tools, `tool_manage`, Yomi extension tools (reserved-name guarded), and the 3 internal orchestration tools (`dispatch_task`, `report_task`, `consult_peer`), with persisted grants applied via `_apply_boot_grants` after orchestration registration. Tools registered without `roles` stay hidden until granted via `tool_manage` (`~/.nika/tool_grants.toml`).
   - Multi-action tools declare their parameter contract at registration (`runtime.register(..., actions=ActionSchema(...))`), evaluated and rendered by the pure `tool_actions.py` module.
   - Freezes each session's visible tools, eager pins, and presentation strategy on first scope creation; `TaskKind.CONSULT` scopes fail closed to `READ_ONLY` and internally guarded tools.
   - `NikaToolRuntime.present_for_session(inner, identity, mode)` wraps the scoped runtime in `CompactToolRuntime` (`tool_compact.py`) or `DisclosureToolRuntime` (`tool_disclosure.py`) according to `[runtime] tool_disclosure` (`auto` default: ≥30 tools or ≥12 KB compacted bytes selects core-pinned on-demand disclosure, keeping the top-level `tools` array byte-stable; see [ADR-0003](../adr/0003-tool-compaction-disclosure.md)), hiding wrapper wiring from the scheduler.
   - Classifies `read`, `grep`, `wiki(action="search")`, read-only `pocket` RPC methods, and read-only `feishu_doc` as `parallel`, and mutating tools as `exclusive` barriers (where any failure or uncertainty automatically truncates subsequent unstarted calls in the batch). Complete calls are schema- and action-type-checked across the whole batch before execution.
   - Enforces the `wiki_git_lock` container lock and maps tool results to `nextloop`'s 5-variant `ToolOutcome` ADT (`Completed`, `Skipped`, `Cancelled`, `UncertainSettled`, `UncertainHanging`).

### Tool presentation modules & adding tools

| Module | Responsibility |
| --- | --- |
| `src/nika/tool_actions.py` | Pure, async-free multi-action parameter contracts (`ActionSpec` / `ActionSchema`), missing-required and unfilled-optional computation, inline Chinese field rendering, and cached JSON Schema validation. |
| `src/nika/tool_compact.py` | Schema-keyword-aware description pruning (preserving instance values and boolean subschemas) and size-based strategy selection (`compact` vs `pinned_disclosure`). |
| `src/nika/tool_disclosure.py` | Stateful `ToolRuntime` decorator: minimal outer projection, empty/`refer` probe interception, whole-batch action type checks, and once-per-session optional hints. |
| `src/nika/tools.py` (`NikaToolRuntime`) | Tool registration, role visibility + pack allowlists, frozen session scopes, fail-closed `CONSULT` filtering, and `present_for_session(...)` wrapper assembly. |

- **Built-in tools:** register in their owning module via `runtime.register(spec, handler, roles=[...], refiner=..., actions=...)`. Omitting `roles` hides the tool from every specialist until granted via `tool_manage`.
- **Yomi extension tools:** place `tool.json` and an executable `run` under `~/.nika/extensions/tools/<name>/`. Names colliding with registered built-ins or `ORCHESTRATION_TOOLS` are skipped with a warning. Extensions default to `EXCLUSIVE` / `NON_IDEMPOTENT` and are hidden until granted.

Full product contracts live in [harness.md](../design/harness.md), [agentwiki.md](../design/agentwiki.md), and [proactive-and-feishu.md](../design/proactive-and-feishu.md).

## Version & independence policy

- Both repositories remain physically separate (`nextloop` and `nika`), verified first as a local end-to-end loop before packaging releases.
- `nika` pins `nextloop`'s `API_VERSION` and `EVENT_SCHEMA_VERSION` and fails closed on mismatch.
