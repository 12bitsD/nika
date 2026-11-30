# nika vision

Status: accepted minimalist product direction (refined 2026-11-06).

## Goal

Build a **personal agent and superagent** for one user's real work in Feishu and the Web. `nika` reduces cognitive load across chat, coding, documents, comments, and direct host execution—without framework ceremony, cache-busting dynamic prefixes, or notification spam.

## Core design principles

- **Direct kernel reuse, zero pass-through wrappers:** `nika` uses [nextloop](https://github.com/12bitsD/nextloop)'s Turn/Step driver, symmetric `parallel`/`exclusive` barrier truncation, `SQLiteEventStore`, internal `AgentLoop` context projection/compaction, and `OpenAI/AnthropicProvider` directly, implementing only channel adapters, the deterministic scheduler, and its concrete `ToolRuntime` ([harness.md](docs/design/harness.md)). Kernel concerns such as the 15-Step Pacing Watermark stay inside nextloop.
- **Cache-safe, one-layer Memory without a Vector DB or dynamic prefix bloat:**
  - **Frozen Session prefix:** `FrozenPrefixAssembler` assembles `RED_LINES.md` → `~/.nika/memory/roles/<specialist>.md` → `~/.nika/memory/MEMORY.md` (at most 200 lines) once per Session. Memory and role edits apply to new Sessions, preserving byte-stable prefixes for active ones.
  - **Private, auditable memory:** the single `~/.nika/memory/` Git repository holds global memory and every specialist's role/Taste notes. Two-stage Dreaming updates it with injection guards and Git history instead of splitting static and dynamic memory tracks.
  - **Pluggable Wiki Registry:** `[wiki.<name>]` mounts existing `0h`, `WorkWiki`, or additional Git repositories with their own protocols and hooks. `wiki_locate` → `wiki_read` → `wiki_propose_or_write` provides progressive disclosure, bounded writes, and Git receipts—no third private Wiki format.
  - **Raw SQLite cross-entry recall:** `session_ctl(action="recent" | "inspect")` reads recent Session surface messages, while `search_trace` queries Nika's independent FTS5 `trace_search_fts` index; neither requires a background LLM call.
- **Deep, orthogonal tools:** workspace `read`/`write`/`edit`/`grep` plus unrestricted host `bash`, approval-gated `git_host_push`, Wiki Registry tools, `search_trace`, `schedule_ctl`, `pocket`, `session_ctl`, `feishu_doc`, and split-permission `lark_read`/`lark_full`, plus the three orchestration tools. Every built-in specialist receives the same host bash; role allowlists still govern the other tools.
- **Declarative v2 specialist routing:** the built-in `main` + `top_talent` + `coder` + `doc_research` + `eval` packs provide defaults, while `[specialists.<name>]` routes choose model/fallback aliases and tool/MCP allowlists. `dispatch_task`, `report_task`, and depth-capped `consult_peer` preserve deterministic task boundaries.
- **Direct host execution:** commands run directly under the deployment OS user without Docker, command allowlists, or cwd containment. Timeout, output caps, process-group cleanup, and sanitized child environments remain execution management. Any required OS-level isolation belongs to the outer deployment, not an embedded sandbox.
- **One Starlette ASGI surface:** `Starlette` + `uvicorn` serve Feishu/Pocket Webhooks, the responsive Web/PWA client, single-user Cookie authentication, attachments, and thread APIs. Unified `output_events` support history and SSE resume via `Last-Event-ID`, with heartbeat and cross-channel state sync.
- **Proactive = cognitive offloading, not spam:** ingress pre-hydration supplies comment anchors, Wiki writes return auditable Git receipts, and a **Single Live Status Card** is patched in place. Pocket and scheduled work remain silent unless reminders or intervention are needed.
- **Unix simplicity for trust & ops:** Feishu `allowlist(open_id)`, code-enforced write denial for behavior files (`AGENTS.md`, `CLAUDE.md`, `skills/**`, `specialists/**`, `.git/**`), serialized Wiki writes via `wiki_git_lock`, and a small CLI for check/status/auth/reload/backup/export/recover/serve. Dedicated tools keep their explicit guards, but raw bash is intentionally uncontained; OS-level trust and isolation belong to the outer deployment.

See [ADR-0002](docs/adr/0002-single-agent-loop.md), [AgentWiki](docs/design/agentwiki.md), and [Proactive & Feishu](docs/design/proactive-and-feishu.md).
