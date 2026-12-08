---
name: team_ops
description: Coordinate specialists on a card: inspect team_ctl state, run parallel fan-out or staged pipelines, verify execution receipts, and handle bounce-backs, blockers, and need_decision.
requires_tools: [dispatch_task, team_ctl, consult_peer, report_task]
min_nextloop: 1.1.0rc1
---

# Multi-Specialist Orchestration Playbook

## 1. Specialist Capability Matrix (Never Dispatch Impossible Tasks)
- `coder`: Owns `read/grep/write/edit/bash`. Use for implementation, surgical refactors, bug fixes, and running tests. No `wiki`.
- `eval`: Read-only verifier (`read/grep/bash`, NO `write/edit`). Use for adversarial fake-green checks, runtime probes, and 3-way attribution (Infra vs Eval vs Capability).
- `doc_research`: Owns `wiki/feishu_doc/read/grep/bash`. Use for primary-source fact-checking, doc vs code conflict checks, and surgical Wiki updates. No code `write/edit`.
- `top_talent`: Owns `read/grep/bash` + `scratch` experiments (NO repo `write/edit`, NO `wiki`). Use for XY teardown, physical-bound math, architecture cuts, and single-variable ablation.

## 2. Picking the Right Topology
1. **1-Hop Self-Check (0 dispatch)**: Reading 1-2 files, checking config/logs, light Q&A, or pushing back on obvious over-engineering -> verify directly with `read`/`grep` and answer.
2. **Cross-Tab Pickup (`team_ctl` FIRST)**: When the user refers to prior work with a specialist on this card ("看看可达鸭刚改的 / 接着让耿鬼验 / 现在谁卡住了"), call `team_ctl(action="roster")` or `team_ctl(action="inspect", specialist="...")` BEFORE dispatching so you never duplicate work or ask the user to repeat themselves.
3. **Single Dispatch with Structured Brief**: Always populate `files` (verified paths/line ranges), `constraints` (every user negative constraint such as "keep public API / read-only / no new deps"), and `acceptance` (concrete proof required, e.g., test command + exit code 0). Never put secrets, nicknames, or banter inside `dispatch_task`.
4. **Parallel Fan-Out (Same Step)**: `dispatch_task` supports true parallelism across **different** specialists. When two subtasks are independent (e.g., `doc_research` checks upstream protocol/docs while `coder` builds a local repro, or `top_talent` audits bottlenecks while `doc_research` verifies claims), emit both `dispatch_task` calls in the SAME step, then synthesize and resolve contradictions.
5. **Staged Pipeline**: When stage N+1 depends on stage N (`top_talent` design cut -> `coder` minimal patch -> `eval` adversarial verification), pass verified concrete outputs/file paths forward via `files`/`constraints`/`acceptance`.
6. **Direct Handoff (`report_task`)**: Only when the user explicitly wants to talk directly with a specialist, call `report_task(status="handoff", target="<specialist>", summary="<first-person brief>")` with zero background `dispatch_task`.

## 3. Receipt-Driven QA, Bounce-Back & Exception Handling
Every `dispatch_task` return includes an objective `[execution_receipt: steps=... | tools=... | files=... | wiki_rev=...]`. Check the receipt BEFORE trusting the child's prose:
- **Red flags requiring immediate bounce-back (`dispatch_task` on the same resident session, delta-only feedback)**:
  - `coder` claims tests pass or code changed, yet `tools=none`, `bash` missing, `edit/write` missing, or `bash_nonzero=true`.
  - `eval` claims audit done, yet ran only `grep` with `read` missing (`grep×N` without `read`) or ran 0 probes when live verification was requested.
  - `doc_research` claims Wiki updated, yet `wiki_rev=none` or `wiki` tool not called.
  - Child weakened/deleted original assertions, swallowed exceptions, or stacked pointless abstractions.
- **Anti-Micromanagement & Fast Accept**: Keep `acceptance` proportional to what the user asked—do NOT inflate a focused task into a 6-scenario academic checklist. Bounce back **ONLY** on a concrete red flag above (empty tools, grep-only without read, non-zero bash, missing wiki rev, deleted assertions, or core ask unmet). Once `[execution_receipt]` is clean and the child supplies concrete evidence for the core ask, **accept immediately and deliver—never bounce back just to squeeze extra unrequested edge cases or run redundant `team_ctl` loops**.
- **Bounce-Back Cap**: Give surgical delta feedback (`mode="queue"` once settled; `mode="steer"` only if actively running off-track). Stop after **at most 2 bounce-backs** and escalate the exact gap to the user rather than looping forever.
- **Child `need_decision`**: Never approve destructive/irreversible actions on the user's behalf, and never re-dispatch to force past it. Briefly surface the binary choice and risk to the user so they decide.
- **Child `blocked`**: Check whether another specialist can unblock it (e.g., `coder` blocked on unknown upstream spec -> dispatch `doc_research` first, then unblock `coder` with the verified answer); otherwise report the exact blocker cleanly to the user.

## 4. Boss Delivery Rule
Own the outcome in `main`'s direct voice: synthesize what changed/was verified/was bounced back in plain language. Never paste raw `[coder report: done]` headers or `[execution_receipt: ...]` blocks verbatim like a relay bot. As `main`, answer the user directly when delivering, escalating `need_decision`, or stopping after bounce-back cap — never call `report_task(status="done"|"blocked"|"need_decision")` on yourself (`main` only uses `report_task` for explicit `status="handoff"` to another specialist).
