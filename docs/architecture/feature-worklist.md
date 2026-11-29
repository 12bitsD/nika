# nika feature worklist

Purpose: track `nika`'s consolidated product modules. Reusable execution features live in [nextloop's worklist](https://github.com/12bitsD/nextloop/blob/main/docs/architecture/feature-worklist.md).

## Core product modules to implement in `nika`

| Module | Responsibility | Accepted minimalist design |
|---|---|---|
| `src/nika/cli.py` | Thin command entrypoint | Argparse declaration and dispatch only; keeps `main`, `run_cli`, `ALL_DECLARED_TOOLS`, and explicit compatibility re-exports while implementation lives in canonical modules. |
| `src/nika/ops.py` | Operations commands & path resolution | Owns `check` / `status` / `auth` / `reload` / `backup` / `recover` handlers plus config and database-path resolution. |
| `src/nika/export.py` | Trajectory export & redaction | Owns grouped OpenAI Chat JSONL writing, session selection, and secret redaction behind a small interface. |
| `src/nika/daemon/{__init__,command,assembly,lifecycle,maintenance}.py` | Configured serve runtime | `__init__.py` exposes the serve contract; `command.py` adapts CLI serve arguments; `assembly.py` wires providers/channels/tools/packs and owns `ALL_DECLARED_TOOLS`; `lifecycle.py` owns boot/shutdown/SIGHUP candidate swaps and grace-drain; `maintenance.py` owns background maintenance and Dreaming construction. |
| `src/nika/db.py` + `src/nika/ledger_records.py` | SQLite ledger & typed records | `db.py` keeps `SCHEMA_SQL` and `NikaLedger` for the seven Nika tables in WAL `nika.db`; `ledger_records.py` owns records, schema/approval constants, row decoders, and `ReplyTarget` JSON codecs. Nextloop-owned tables remain untouched. |
| `src/nika/scheduler.py` + `src/nika/delivery.py` + `src/nika/orchestration.py` | Deterministic routing, delivery & handoff | Scheduler owns dedup, 1-hop binding, task stages, and specialist execution; delivery owns `SchedulerDeps`, delivery owner, and recovery summaries; orchestration owns `report_task`, atomic handoff, and read-only `consult_peer` with `depth=1` hard lock ([harness.md](../design/harness.md)). |
| `src/nika/http_app.py` + `src/nika/webhook_ingress.py` | ASGI routes, SSE & webhook parsing | `http_app.py` keeps Starlette routes, SSE streams, `HttpDaemonDeps`, `create_http_app`, and `NikaHttpServer`; `webhook_ingress.py` owns bounded body/multipart readers, Feishu signature/token verification, and Feishu/Pocket payload parsing. |
| `src/nika/feishu.py` + `src/nika/feishu_live.py` + `src/nika/feishu_doc.py` + `src/nika/lark_tools.py` | Feishu channels, documents & scoped Lark tools | Owner allowlists, `Comment-as-Anchor`, targeted H2 `block_replace` / `append` edits with `revision_id` and read-back verification (no full-doc overwrite), Single Live Status Card, WS/state sync, and split `lark_read` / `lark_full` permissions ([proactive-and-feishu.md](../design/proactive-and-feishu.md)). |
| `src/nika/pocket.py` (`PocketAdapter` + `pocket` tool) | Pocket scheduled ingress & native RPC client | Inbound `POST /webhooks/pocket` → `202 Accepted` + one-time callback write-back (silent on Feishu by default); outbound `pocket(method, params)` direct HTTP to `/v1/rpc/{method}` without MCP ([harness.md](../design/harness.md)). |
| `src/nika/workspace.py` + `src/nika/shell_guard/{__init__,policy,parser,rules}.py` + `src/nika/sandbox.py` | Workspace I/O, host-bash validation & execution isolation | Workspace keeps path containment, file tools, and bounded process execution; shell_guard owns the deep host-bash validator with policy schemas, parsing, and command/path rules; sandbox owns ExecBackend profiles, Colima Docker, and approval-gated host push. |
| `src/nika/wiki.py` + `src/nika/wiki_registry.py` + `skills/wiki/SKILL.md` | Long-term knowledge & Git-backed writes | Mount existing work and personal Git repos directly; progressive `wiki_locate` → `wiki_read` → `wiki_propose_or_write`, H2 outlines, code-enforced protected paths, and auditable `repo:path@sha` receipts ([agentwiki.md](../design/agentwiki.md)). |
| `src/nika/memory_prefix.py` + `src/nika/dreaming.py` + `src/nika/sessions.py` + `src/nika/trace_tools.py` + `src/nika/schedules.py` | Memory, recall, trace retention & local schedules | Frozen session prefixes, one-layer Memory Dreaming, SQLite session recall, FTS search/two-stage purge, and once/cron execution remain separate deep modules. |
| `src/nika/tools.py` + `src/nika/orchestration.py` | Deep Tool Catalog & orchestration tools | `NikaToolRuntime` owns schema validation, role visibility, frozen session scopes, and `present_for_session` assembly; built-ins cover workspace, knowledge, Feishu, Pocket, operations, `dispatch_task`, `report_task`, and `consult_peer`. Step pacing stays in nextloop. |
| `src/nika/tool_actions.py` + `src/nika/tool_compact.py` + `src/nika/tool_disclosure.py` + `src/nika/tool_admin.py` | Tool definition compaction, on-demand disclosure & self-service grants | Pure action contracts/rendering/cached validation (`tool_actions.py`), schema-keyword-aware description pruning (`tool_compact.py`), size-based `auto` disclosure between Compact Full and Pinned Deferred with whole-batch type checks (`tool_disclosure.py`), and `tool_manage` (`ls`/`grant`/`revoke`/`pin`/`unpin`) persisted atomically in `~/.nika/tool_grants.toml` ([ADR-0003](../adr/0003-tool-compaction-disclosure.md)). |
| `src/nika/eval/{runner,stage1,stage2,stage3,stage4,fixtures}.py` + `scripts/eval.py` | Live-model evaluation & shared eval fixtures | `runner.py` owns provider settings, grounded judging, result classification, and bounded retries; stage modules own Stage 1–4 suites; `fixtures.py` owns in-process contract servers and Git/document fixtures. `scripts/eval.py` is the Stage 0–4 CLI. |
| `specialists/**` + `skills/**` (read-only config packs) | `1 main + 4 specialists` persona & allowlists | `main`, `top_talent`, `coder`, `doc_research`, `eval` packs (SP + Skills + tool allowlist), loaded as-is by scheduler; evolved offline by a separate RSI repo ([harness.md](../design/harness.md)). |
| `scripts/verify.sh` + `scripts/check_hygiene.py` + `scripts/spikes/**` | Verification gates & archival live probes | Verify runs Bits, Ruff, strict mypy, pytest, and hygiene across maintained code; Ruff/mypy/hygiene recursively cover all `src`, `tests`, and `scripts` Python paths. Spikes remain standalone probes. |
| `tests/{conftest,support}.py` + seven domain suites | Domain-aligned black-box regressions & test-only helpers | `test_foundation_config.py`, `test_ledger_export.py`, `test_scheduler_delivery.py`, `test_tools_wiki.py`, `test_shell_guard_sandbox.py`, `test_channels_http.py`, and `test_memory_dreaming_ops.py` replace the milestone-era files. `tests/conftest.py` contains only the autouse leak check; shared builders, HTTP clients, config writers, and contract doubles live in `tests/support.py`; legacy testing/eval shims are removed. |

## Explicitly cut

- Background LLM micro-summary generation (`L0`) and dynamic prompt-prefix Wiki index (`L1`) that bloat prefixes or break KV cache.
- A separate third private Wiki repository/schema: Nika mounts the existing work and personal Wiki Git repos directly.
- Redis, Postgres, message queues, or a separate scheduler database for a single-user deployment.
- An MCP wrapper around first-party Pocket APIs (native HTTP `/v1/rpc/{method}` is already clean and scoped).
- Multiple public IM bot accounts per specialist, free-form inter-agent group chat, and recursive `consult_peer` (`depth > 1`).
- Custom `[b11]` Markdown-to-Feishu-Block bidirectional compiler.
- `lite / pro / promax` budget profiles and `configure_budget` tool.
- Separate `ls`, `wiki_read`, `clear_working_context`, `list_sessions`, `get_trajectory`, and `export_trajectories` tools.
- Custom `trace/v1` and `aift/v1` export specs.
- Pass-through Adapter wrappers around `nextloop`'s store, context builder, and providers.
- Coupling Nika's harness to unfinished Device Link transport details before the standalone protocol ships.
