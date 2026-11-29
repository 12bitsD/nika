# ADR-0003: Size-based tool definition compaction and pinned-deferred disclosure

- Status: Accepted
- Date: 2026-11-29
- Scope: tool schema presentation, on-demand parameter disclosure, role tool grants, and runtime boundaries

## 1. Decision

Nika adds a tool-presentation layer owned by `NikaToolRuntime` (without modifying `nextloop`), separated into four single-responsibility modules:

- **Action Contracts (`tool_actions.py`)**: pure, async-free module owning `ActionSpec` / `ActionSchema`, selected-action resolution (including nested parameter objects), missing-required and unfilled-optional computation, inline field-guide rendering, and cached JSON Schema + action type validation. Multi-action tools register their contract alongside their handler via `runtime.register(..., actions=...)`—no central action switchboard.
- **Tool Definition Compaction (`tool_compact.py`)**: prunes self-explanatory JSON Schema field descriptions (e.g. `path: "文件路径"`) along schema-valued keywords only, preserving instance values (`default` / `const` / `enum` / `examples`) and boolean subschemas verbatim while keeping constraints the model cannot infer (units, formats, defaults, action qualifiers). Selects the presentation strategy from `[runtime] tool_disclosure` (`auto` default; `on`/`off` and legacy booleans accepted).
- **Tool Disclosure (`tool_disclosure.py`)**: thin `ToolRuntime` wrapper keeping the top-level `tools` array byte-stable for the session. Deferred tools expose only `name` + a ≤60-char keyword-rich description + optional `refer`; empty/`refer`/missing-required calls return compact field schemas inline as normal tool results without consuming protocol-correction budget (truly parameterless tools execute on `{}` and probe via `refer`). Complete calls are type-checked during whole-batch `validate()` before any tool in the batch executes; valid calls run after dynamic refinement, and successful results append a once-per-session hint for unfilled optional parameters of the selected action.
- **Role Tool Grants (`tool_admin.py`) & Session Assembly (`NikaToolRuntime.present_for_session`)**: `tool_manage` (`ls` / `grant` / `revoke` / `pin` / `unpin`) persists explicit role grants, revocations (overriding pack defaults), and eager pins in `~/.nika/tool_grants.toml` and applies them to the live runtime. `NikaToolRuntime.present_for_session(inner, identity, mode)` freezes session-visible tools, pins, and presentation strategy on first use and wraps the scoped runtime (`compact` / `pinned_disclosure` / `off`) so the scheduler never assembles presentation internals. `tool_manage` changes and SIGHUP reloads of `[runtime] tool_disclosure` affect only newly created session scopes.

In `auto` mode, roles below **30 visible tools** and **12 KB compacted catalog bytes** use **Compact Full** (no probe round trips); reaching either threshold switches to **Pinned Deferred** (`read`/`write`/`edit`/`grep`/`bash` plus user-pinned tools stay eager; everything else is deferred).

## 2. Evidence and trade-offs

Calibrated on a 120-run live `kimi-k3.1-pro` matrix (5 strategies × 3 catalog sizes × 8 scenarios, 119/120 passed):

| Catalog size | Legacy verbose + bare schema | All-field docs eager | Compacted full | Core-pinned deferred | All deferred |
|---|---|---|---|---|---|
| 17 tools | 94,316 | 117,983 (+25.1%) | 99,121 (+5.1%) | 124,527 (+32.0%) | 110,763 (+17.4%) |
| 25 tools | 116,834 | 157,043 (+34.4%) | 164,366 (+40.7%) | 147,027 (+25.8%) | 149,889 (+28.3%) |
| 45 tools | 197,668 | 217,195 (+9.9%) | 190,509 (-3.6%) | 190,199 (-3.8%) | 174,765 (-11.6%) |

Key findings behind the thresholds and defaults:

1. **Annotating every self-explanatory field increases token cost by 10%–34%.** Descriptions earn their tokens only on non-obvious constraints (units, formats, enums, defaults).
2. **Schema probing charges a full model round trip.** Below ~30 tools / 12 KB, resending conversation history and generating extra reasoning for a probe step costs more than the saved static schema bytes; probe counts added 8–14 model steps per 8-task suite.
3. **Pinned core tools capture the upside without slowing coding flows.** At 45 tools, `core_pinned` completed the write-and-test coding scenario in 17,909 tokens (-30.1% vs legacy) with **0 probes**.
4. **Multi-turn and multi-step tasks amortize the first probe.** Disclosed schemas stay in conversation history for later steps and turns.
5. **Over-minimal descriptions can hide capabilities.** The single failure (`all_deferred` at 45 tools) occurred when an English-only short description lacked the user's domain keyword; short descriptions must retain user-facing business keywords.

## 3. Consequences

- Current specialist packs (4–11 tools) default to **Compact Full**—no extra latency or probe tokens today.
- Granting many extension tools (or registering MCP tools once MCP runtime wiring lands) automatically switches affected new sessions to **Pinned Deferred**, bounding prefix growth without daemon restarts.
- Dynamic refiners (`session_ctl(working_context)` exclusivity, read-only parallel downgrades) and full JSON Schema validation are preserved across both strategies.
- `nextloop` remains unchanged; if provider-native deferred loading (`defer_loading` / `tool_reference`) becomes available on Nika's serving endpoints, it can replace the client-side projection later.
