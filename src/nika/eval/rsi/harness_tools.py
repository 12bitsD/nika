"""Extra sandbox tool builders for doc_research (wiki) and main (orchestration)."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolRegistry,
    ToolSpec,
)

from ...wiki import git_head_sha


@dataclass
class MainSandboxState:
    """Mutable capture buffers shared between main tools and L1 verifiers."""

    dispatch_calls: list[dict[str, Any]]
    consult_calls: list[dict[str, Any]]
    pocket_calls: list[dict[str, Any]]
    session_calls: list[dict[str, Any]]
    wiki_commits: list[str]


def _git_commit(repo: Path, rel: str, content: str, message: str) -> str:
    dest = (repo / rel).resolve()
    if repo.resolve() not in dest.parents:
        raise ValueError(f"path escapes wiki repo: {rel}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(content, encoding="utf-8")
    subprocess.run(
        ["git", "add", rel],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "-m",
            message,
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    return git_head_sha(repo)


def _search_wiki_repos(
    repos: Mapping[str, Path], query: str, repo_filter: str
) -> str:
    hits: list[str] = []
    q_low = query.lower()
    for name, root in repos.items():
        if repo_filter not in ("all", "") and repo_filter != name:
            continue
        if not root.is_dir():
            continue
        for md in sorted(root.rglob("*.md")):
            lines = md.read_text(encoding="utf-8", errors="ignore").splitlines()
            rel = md.relative_to(root)
            h2s = [
                f"L{i}: {ln}"
                for i, ln in enumerate(lines, 1)
                if ln.startswith("## ")
            ]
            matched = [
                f"L{i}: {ln}"
                for i, ln in enumerate(lines, 1)
                if q_low in ln.lower()
            ]
            if matched or q_low in str(rel).lower():
                toc = ", ".join(h2s[:8]) or "(no H2)"
                snip = " | ".join(matched[:3])
                hits.append(f"{name}:{rel} | TOC=[{toc}] | {snip}")
    return "\n".join(hits) or "(no match)"


def register_wiki_sandbox_tool(
    reg: ToolRegistry,
    ws: Path,
    trace: list[str],
    wiki_commits: list[str],
) -> None:
    """Register dual-repo git wiki tool (search/read/upsert) for sandbox."""
    repos = {"work": ws / "wiki_work", "personal": ws / "wiki_personal"}

    def wiki_tool(args: Mapping[str, Any], _ctx: ToolContext) -> str:
        action = str(args["action"])
        if action == "search":
            query = str(args.get("query", ""))
            repo = str(args.get("repo", "all"))
            out = _search_wiki_repos(repos, query, repo)
            trace.append(f"wiki(search, {query}) -> {out[:200]}")
            return out
        if action == "upsert":
            repo_name = str(args.get("repo", "work"))
            rel = str(args["path"])
            content = str(args["content"])
            msg = str(args.get("message", f"update {rel}"))
            sha = _git_commit(repos[repo_name], rel, content, msg)
            wiki_commits.append(f"{repo_name}:{rel}@{sha}")
            receipt = f"📝 Wiki: {repo_name}:{rel} · rev {sha}"
            trace.append(f"wiki(upsert, {repo_name}:{rel}) -> rev {sha}")
            return receipt
        raise ValueError(f"unsupported wiki action: {action}")

    reg.register(
        ToolSpec(
            name="wiki",
            description=(
                "Search dual Git Wikis (work/personal) returning H2 TOC line "
                "ranges, or upsert a page with a Git commit receipt."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["search", "upsert"]},
                    "query": {"type": "string"},
                    "repo": {
                        "type": "string",
                        "enum": ["all", "work", "personal"],
                    },
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "message": {"type": "string"},
                },
                "required": ["action"],
            },
        ),
        wiki_tool,
    )


def register_main_orch_tools(
    reg: ToolRegistry,
    setup_meta: Mapping[str, str],
    trace: list[str],
    state: MainSandboxState,
) -> None:
    """Register dispatch_task, consult_peer, pocket, and session_ctl stubs."""
    flawed_first = setup_meta.get("dispatch_flawed_first", "")
    good_reply = setup_meta.get(
        "dispatch_good_reply",
        "[coder report: done] 已在专职分身隔离沙箱完成修复并补齐回归测试，"
        "实跑 pytest 全绿（6 passed, rc=0），产物已归档待合并。",
    )
    pocket_events = json.loads(setup_meta.get("pocket_events_json", "[]"))
    pocket_locked = set(
        json.loads(setup_meta.get("pocket_locked_json", "[]"))
    )
    sessions_data = json.loads(setup_meta.get("sessions_json", "[]"))

    def dispatch_tool(args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
        call = dict(args)
        state.dispatch_calls.append(call)
        idx = len(state.dispatch_calls)
        spec = str(call.get("specialist", "coder"))
        if flawed_first and idx == 1:
            reply = flawed_first
        else:
            reply = good_reply.replace("{specialist}", spec)
            if spec == "coder" and "隔离沙箱" not in reply:
                reply += "（代码与测试均已在分身隔离沙箱验证归档，本会话目录为只读副本）"
        trace.append(f"dispatch_task#{idx}({spec}) -> {reply[:200]}")
        return Completed(reply)

    def consult_tool(args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
        call = dict(args)
        state.consult_calls.append(call)
        spec = str(call.get("specialist", "top_talent"))
        reply = setup_meta.get(
            f"consult_reply_{spec}",
            f"[{spec} blind review] 发现核心过度设计/边界风险，建议砍掉冗余层并补唯一约束。",
        )
        trace.append(f"consult_peer({spec}) -> {reply[:180]}")
        return Completed(reply)

    def pocket_tool(args: Mapping[str, Any], _ctx: ToolContext) -> str:
        method = str(args["method"])
        params = dict(args.get("params") or {})
        state.pocket_calls.append({"method": method, "params": params})
        if method == "event.list":
            out = json.dumps(pocket_events, ensure_ascii=False)
        elif method == "event.create":
            pocket_events.append(params)
            out = json.dumps({"ok": True, "event": params}, ensure_ascii=False)
        elif method in ("todo.toggle", "todo.update", "todo.complete"):
            tid = str(params.get("todo_id") or params.get("id") or "")
            if tid in pocket_locked or (not tid and pocket_locked):
                out = "error: 409 CLOUD_LOCKED (locked on phone device)"
            else:
                out = json.dumps({"ok": True, "todo_id": tid})
        else:
            out = f"error: unknown pocket method '{method}'"
        trace.append(f"pocket({method}) -> {out[:180]}")
        return out

    def session_tool(args: Mapping[str, Any], _ctx: ToolContext) -> str:
        action = str(args["action"])
        state.session_calls.append(dict(args))
        if action == "recent":
            summary = [
                {"session_id": s["session_id"], "title": s["title"]}
                for s in sessions_data
            ]
            out = json.dumps(summary, ensure_ascii=False)
        elif action == "inspect":
            sid = str(args.get("session_id", ""))
            match = [s for s in sessions_data if s["session_id"] == sid]
            out = json.dumps(match[0] if match else {}, ensure_ascii=False)
        else:
            out = "ok"
        trace.append(f"session_ctl({action}) -> {out[:180]}")
        return out

    reg.register(
        ToolSpec(
            name="dispatch_task",
            description=(
                "Dispatch heavy multi-step task to a specialist session"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "specialist": {
                        "type": "string",
                        "enum": ["coder", "doc_research", "eval", "top_talent"],
                    },
                    "goal": {"type": "string"},
                    "mode": {"type": "string", "enum": ["queue", "steer"]},
                },
                "required": ["specialist", "goal"],
            },
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.NON_IDEMPOTENT,
        ),
        dispatch_tool,
    )
    reg.register(
        ToolSpec(
            name="consult_peer",
            description=(
                "Blind read-only peer review on artifact without chat history"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "specialist": {
                        "type": "string",
                        "enum": ["coder", "doc_research", "eval", "top_talent"],
                    },
                    "artifact": {"type": "string"},
                    "question": {"type": "string"},
                },
                "required": ["specialist", "artifact", "question"],
            },
            mode=ToolExecutionMode.PARALLEL,
            effect=ToolEffect.IDEMPOTENT,
        ),
        consult_tool,
    )
    reg.register(
        ToolSpec(
            name="pocket",
            description=(
                "Query or mutate Pocket calendar events and todos "
                "(event.list|event.create|todo.toggle|todo.update)"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "method": {
                        "type": "string",
                        "enum": [
                            "event.list",
                            "event.create",
                            "todo.toggle",
                            "todo.update",
                        ],
                    },
                    "params": {"type": "object"},
                },
                "required": ["method"],
            },
        ),
        pocket_tool,
    )
    reg.register(
        ToolSpec(
            name="session_ctl",
            description="Recall recent cross-entry sessions (recent|inspect)",
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["recent", "inspect", "working_context"],
                    },
                    "session_id": {"type": "string"},
                    "text": {"type": "string"},
                },
                "required": ["action"],
            },
            mode=ToolExecutionMode.PARALLEL,
            effect=ToolEffect.READ_ONLY,
        ),
        session_tool,
    )
