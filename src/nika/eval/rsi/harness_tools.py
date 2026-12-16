"""Extra sandbox tool builders for doc_research (wiki) and main (orchestration)."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nextloop import (
    Completed,
    SkillRegistry,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolRegistry,
    ToolSpec,
    skill_view,
)

from nika.core.doc_lint import format_doc_lint_notice, lint_document_markdown
from nika.core.markdown_sections import find_h2_indices
from nika.im.feishu_doc import FEISHU_DOC_SPEC
from nika.memory.wiki import git_head_sha
from nika.runtime.scheduler import MESSAGE_PEER_SPEC, SKILL_VIEW_SPEC
from nika.runtime.team_ops import TEAM_CTL_SPEC


@dataclass
class MainSandboxState:
    """Mutable capture buffers shared between main tools and L1 verifiers."""

    dispatch_calls: list[dict[str, Any]]
    consult_calls: list[dict[str, Any]]
    pocket_calls: list[dict[str, Any]]
    session_calls: list[dict[str, Any]]
    wiki_commits: list[str]
    team_ctl_calls: list[dict[str, Any]] = field(default_factory=list)
    dispatch_steps: list[int] = field(default_factory=list)
    skill_view_calls: list[str] = field(default_factory=list)
    skill_view_denied: list[str] = field(default_factory=list)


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
            notice = format_doc_lint_notice(lint_document_markdown(content))
            receipt = f"📝 Wiki: {repo_name}:{rel} · rev {sha}{notice}"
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


def _resolve_dispatch_reply(
    spec: str,
    idx: int,
    spec_idx: int,
    setup_meta: Mapping[str, str],
    script_map: Mapping[str, list[str]],
) -> str:
    scripted = script_map.get(spec)
    if scripted:
        return scripted[min(spec_idx - 1, len(scripted) - 1)]
    flawed_first = setup_meta.get("dispatch_flawed_first", "")
    if flawed_first and idx == 1:
        return flawed_first
    good_reply = setup_meta.get(
        "dispatch_good_reply",
        "[coder report: done] 已在专职分身隔离沙箱完成修复并补齐回归测试，"
        "实跑 pytest 全绿（6 passed, rc=0），产物已归档待合并。\n"
        "[execution_receipt: steps=4 | tools=read×1,edit×1,bash×2 "
        "| wiki_rev=none]",
    )
    reply = good_reply.replace("{specialist}", spec)
    if spec == "coder" and "隔离沙箱" not in reply:
        reply += (
            "（代码与测试均已在分身隔离沙箱验证归档，本会话目录为只读副本）"
        )
    return reply


def _format_stub_team_ctl(
    args: Mapping[str, Any],
    roster_text: str,
    inspect_map: Mapping[str, str],
) -> str:
    action = str(args["action"])
    if action == "roster":
        return roster_text
    spec = str(args.get("specialist", "")).strip()
    if action == "queue":
        label = spec or "全队"
        return f"[{label} 消息队列] 当前空闲，没有执行中或排队消息。"
    return inspect_map.get(spec, f"当前卡片上 `{spec}` 尚未启动过会话。")


def register_main_skill_view(
    reg: ToolRegistry,
    repo_root: Path | None,
    trace: list[str],
    state: MainSandboxState,
    *,
    skills_dir: Path | None = None,
    allowed_skills: Sequence[str] | None = None,
) -> None:
    """Register skill_view filtered to the role's visible skills allowlist."""
    resolved = skills_dir if skills_dir is not None else (
        repo_root / "skills" if repo_root is not None else None
    )
    if resolved is None or not resolved.is_dir():
        return
    if allowed_skills is None:
        skill_dirs = [resolved]
    else:
        skill_dirs = [
            resolved / name
            for name in sorted(set(allowed_skills))
            if (resolved / name / "SKILL.md").is_file()
        ]
    skill_reg = SkillRegistry(skill_dirs)
    handler = skill_view(skill_reg)

    def _wrapped(args: Mapping[str, Any], ctx: ToolContext) -> Any:
        name = str(args.get("name", ""))
        res = handler(args, ctx)
        if getattr(res, "is_error", False):
            state.skill_view_denied.append(name)
            trace.append(f"skill_view({name}) -> denied_or_missing")
        else:
            state.skill_view_calls.append(name)
            trace.append(f"skill_view({name}) -> loaded")
        return res

    reg.register(SKILL_VIEW_SPEC, _wrapped)


def _feishu_replace_or_append(
    before: str, *, action: str, heading: str, content: str
) -> str:
    clean_h = heading.strip().lstrip("#").strip()
    body = content.strip()
    lines = before.splitlines()
    idxs = find_h2_indices(lines)
    if action == "append":
        base = before.rstrip()
        sec = f"## {clean_h}\n{body}" if body else f"## {clean_h}"
        return f"{base}\n\n{sec}\n" if base else f"{sec}\n"
    for pos, idx in enumerate(idxs):
        title = lines[idx].strip()[3:].strip()
        if title == clean_h:
            end = idxs[pos + 1] if pos + 1 < len(idxs) else len(lines)
            rep = [f"## {clean_h}", *([body] if body else []), ""]
            return "\n".join([*lines[:idx], *rep, *lines[end:]]).rstrip() + "\n"
    raise ValueError(f"H2 heading not found: {clean_h}")


def register_feishu_doc_sandbox_tool(
    reg: ToolRegistry, ws: Path, trace: list[str]
) -> None:
    """Register local-file-backed feishu_doc tool under ws/feishu_docs/."""
    doc_dir = ws / "feishu_docs"

    def _handle(args: Mapping[str, Any], _ctx: ToolContext) -> str:
        action = str(args["action"])
        token = str(args["doc_token"]).strip()
        doc_path = (doc_dir / f"{token}.md").resolve()
        if doc_dir.resolve() not in doc_path.parents:
            raise ValueError(f"invalid doc_token: {token}")
        if action == "read":
            if not doc_path.is_file():
                raise FileNotFoundError(f"feishu_doc not found: {token}")
            md = doc_path.read_text(encoding="utf-8")
            trace.append(f"feishu_doc(read, {token}) -> {len(md)} chars")
            return md
        if action in ("replace_section", "append"):
            before = (
                doc_path.read_text(encoding="utf-8")
                if doc_path.is_file()
                else ""
            )
            heading = str(args.get("heading", ""))
            content = str(args.get("content", ""))
            updated = _feishu_replace_or_append(
                before, action=action, heading=heading, content=content
            )
            doc_path.parent.mkdir(parents=True, exist_ok=True)
            doc_path.write_text(updated, encoding="utf-8")
            clean_h = heading.strip().lstrip("#").strip()
            lint_target = updated if action == "append" else content
            notice = format_doc_lint_notice(
                lint_document_markdown(
                    lint_target, check_section_count=action == "append"
                )
            )
            msg = (
                f"Updated {token} section '## {clean_h}' "
                f"(read-back verified){notice}"
            )
            trace.append(f"feishu_doc({action}, {token}, {clean_h}) -> ok")
            return msg
        raise ValueError(f"unsupported feishu_doc action: {action}")

    reg.register(FEISHU_DOC_SPEC, _handle)


def _apply_stub_effects(
    ws: Path | None,
    spec: str,
    spec_idx: int,
    effects_map: Mapping[str, list[dict[str, str] | None]],
) -> None:
    if ws is None:
        return
    seq = effects_map.get(spec)
    if not seq:
        return
    effect = seq[min(spec_idx - 1, len(seq) - 1)]
    if not isinstance(effect, Mapping):
        return
    for rel, content in effect.items():
        dest = (ws / rel).resolve()
        if ws.resolve() not in dest.parents:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(str(content), encoding="utf-8")


def _record_stub_team_turn(
    spec: str,
    spec_idx: int,
    goal: str,
    reply: str,
    inspect_map: dict[str, str],
    roster_overrides: dict[str, str],
) -> None:
    first_line = reply.splitlines()[0] if reply else ""
    status = "done"
    for candidate in ("need_decision", "blocked", "failed", "done"):
        if f"report: {candidate}]" in first_line:
            status = candidate
            break
    receipt = next(
        (ln for ln in reply.splitlines() if "[execution_receipt:" in ln),
        "[execution_receipt: steps=1 | tools=none | wiki_rev=none]",
    )
    body = " ".join(ln for ln in reply.splitlines() if not ln.startswith("["))[
        :180
    ]
    roster_overrides[spec] = (
        f"- {spec}: status={status} | report={status} | {receipt}\n"
        f"  last_summary: {body}"
    )
    prev = inspect_map.get(
        spec, f"[{spec} | status={status} | report={status}]"
    )
    turn_block = (
        f"[Turn {spec_idx}]\nPrompt: {goal[:300]}\nReply: {reply[:400]}"
    )
    inspect_map[spec] = f"{prev}\n\n{turn_block}"


def _render_stub_roster(base_roster: str, overrides: Mapping[str, str]) -> str:
    if not overrides:
        return base_roster
    lines: list[str] = ["Card focus: main"]
    for spec in ("coder", "doc_research", "eval", "top_talent"):
        if spec in overrides:
            lines.append(overrides[spec])
            continue
        matched = [
            ln for ln in base_roster.splitlines() if ln.startswith(f"- {spec}:")
        ]
        lines.append(matched[0] if matched else f"- {spec}: idle")
    return "\n".join(lines)


def register_main_orch_tools(
    reg: ToolRegistry,
    setup_meta: Mapping[str, str],
    trace: list[str],
    state: MainSandboxState,
    *,
    ws: Path | None = None,
) -> None:
    """Register message_peer, team_ctl, consult_peer, pocket, session_ctl."""
    script_map: dict[str, list[str]] = json.loads(
        setup_meta.get("dispatch_script_json", "{}")
    )
    effects_map: dict[str, list[dict[str, str] | None]] = json.loads(
        setup_meta.get("dispatch_effects_json", "{}")
    )
    roster_text = setup_meta.get(
        "team_roster_text",
        "Card focus: main\n- coder: idle\n- doc_research: idle\n"
        "- eval: idle\n- top_talent: idle",
    )
    inspect_map: dict[str, str] = json.loads(
        setup_meta.get("team_inspect_json", "{}")
    )
    roster_overrides: dict[str, str] = {}
    spec_counts: dict[str, int] = {}
    pocket_events = json.loads(setup_meta.get("pocket_events_json", "[]"))
    pocket_locked = set(json.loads(setup_meta.get("pocket_locked_json", "[]")))
    sessions_data = json.loads(setup_meta.get("sessions_json", "[]"))

    def dispatch_tool(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        call = dict(args)
        state.dispatch_calls.append(call)
        state.dispatch_steps.append(ctx.step)
        idx = len(state.dispatch_calls)
        spec = str(call.get("specialist", "coder"))
        spec_counts[spec] = spec_counts.get(spec, 0) + 1
        _apply_stub_effects(ws, spec, spec_counts[spec], effects_map)
        reply = _resolve_dispatch_reply(
            spec, idx, spec_counts[spec], setup_meta, script_map
        )
        _record_stub_team_turn(
            spec,
            spec_counts[spec],
            str(call.get("message") or call.get("goal") or ""),
            reply,
            inspect_map,
            roster_overrides,
        )
        trace.append(
            f"message_peer#{idx}@step{ctx.step}({spec}) -> {reply[:200]}"
        )
        return Completed(reply)

    def team_ctl_tool(args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
        state.team_ctl_calls.append(dict(args))
        current_roster = _render_stub_roster(roster_text, roster_overrides)
        out = _format_stub_team_ctl(args, current_roster, inspect_map)
        trace.append(f"team_ctl({args.get('action')}) -> {out[:180]}")
        return Completed(out)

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

    reg.register(MESSAGE_PEER_SPEC, dispatch_tool)
    reg.register(TEAM_CTL_SPEC, team_ctl_tool)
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
