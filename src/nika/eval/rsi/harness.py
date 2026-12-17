"""Isolated execution harness running real nextloop AgentLoop on RSI cases."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from nextloop import (
    AgentLoop,
    CandidateRequest,
    Completed,
    FinalMessage,
    LoopConfig,
    ModelProvider,
    ProviderError,
    SQLiteEventStore,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolRegistry,
    ToolSpec,
    TurnContext,
)

from nika.core.tool_provenance import ProvenanceEventStore
from nika.workspace.rsi_sandbox import SandboxProfile, bash_wrapper_for

from .harness_tools import (
    MainSandboxState,
    register_feishu_doc_sandbox_tool,
    register_main_orch_tools,
    register_main_skill_view,
    register_wiki_sandbox_tool,
)
from .live_scheduler import execute_live_scheduler_case
from .schema import ExecutionArtifacts, ProbeReport, RsiCase

_DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[4]


class RetryingProvider:
    """Thin retry wrapper for transient provider/transport errors."""

    def __init__(
        self,
        inner: ModelProvider,
        max_retries: int = 3,
        call_timeout: float = 300.0,
    ) -> None:
        self._inner = inner
        self._max_retries = max_retries
        self._call_timeout = call_timeout

    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> Any:
        for retry in range(self._max_retries):
            try:
                return await asyncio.wait_for(
                    self._inner.complete(
                        request, attempt=attempt + retry, cancel=cancel
                    ),
                    timeout=self._call_timeout,
                )
            except (ProviderError, TimeoutError) as exc:
                if retry + 1 >= self._max_retries:
                    raise
                print(
                    f"[retry {retry + 1}/{self._max_retries - 1}] "
                    f"{request.session_id}: {type(exc).__name__}: {exc}",
                    flush=True,
                )
                await asyncio.sleep(1.5 * (retry + 1))
        raise RuntimeError("retry loop exhausted")


class _MessageCollector:
    def __init__(self) -> None:
        self.messages: list[FinalMessage] = []

    async def deliver(self, message: FinalMessage) -> None:
        self.messages.append(message)


def _resolve_in_root(root: Path, raw_path: str) -> Path:
    resolved_root = root.resolve()
    target = (resolved_root / raw_path).resolve()
    if resolved_root not in target.parents and target != resolved_root:
        raise ValueError(f"path escapes workspace: {raw_path}")
    return target


_SEARCHABLE_SUFFIXES = frozenset(
    {".py", ".md", ".toml", ".sql", ".json", ".txt"}
)


def _grep_file_hits(
    fp: Path,
    root: Path,
    pattern: str,
    rx: re.Pattern[str] | None,
) -> list[str]:
    if not fp.is_file() or "__pycache__" in fp.parts:
        return []
    if fp.suffix not in _SEARCHABLE_SUFFIXES:
        return []
    rel = fp.relative_to(root)
    hits: list[str] = []
    for idx, line in enumerate(
        fp.read_text(encoding="utf-8", errors="ignore").splitlines(), 1
    ):
        matched = bool(rx.search(line)) if rx else (pattern in line)
        if matched:
            hits.append(f"{rel}:{idx}: {line.strip()}")
    return hits


def _resolve_read_target(ws: Path, raw_path: str) -> Path:
    if raw_path.startswith("work:"):
        sub = raw_path.removeprefix("work:")
        return _resolve_in_root(ws / "wiki_work", sub)
    if raw_path.startswith("personal:"):
        sub = raw_path.removeprefix("personal:")
        return _resolve_in_root(ws / "wiki_personal", sub)
    return _resolve_in_root(ws, raw_path)


def _register_read_grep(
    reg: ToolRegistry, ws: Path, trace: list[str]
) -> None:
    def read_tool(args: Mapping[str, Any], _ctx: ToolContext) -> str:
        raw = str(args["path"])
        target = _resolve_read_target(ws, raw)
        if target.is_dir():
            out = "\n".join(sorted(x.name for x in target.iterdir()))
            trace.append(f"read({raw}) [dir] -> {out[:300]}")
            return out
        if not target.is_file():
            trace.append(f"read({raw}) -> FileNotFoundError")
            raise FileNotFoundError(f"no such file: {raw}")
        lines = target.read_text(encoding="utf-8").splitlines()
        start = max(1, int(args.get("start_line", 1))) - 1
        end = int(args.get("end_line", start + 250))
        snippet = "\n".join(
            f"{i}: {line}"
            for i, line in enumerate(lines[start:end], start + 1)
        )
        trace.append(f"read({raw}) -> {len(lines)} lines")
        return snippet

    def grep_tool(args: Mapping[str, Any], _ctx: ToolContext) -> str:
        pattern = str(args["pattern"])
        sub = str(args.get("path", "")).strip()
        root = ws.resolve()
        base = _resolve_in_root(ws, sub) if sub else root
        rx = re.compile(pattern) if _valid_regex(pattern) else None
        hits: list[str] = []
        files = [base] if base.is_file() else sorted(base.rglob("*"))
        for fp in files:
            hits.extend(_grep_file_hits(fp, root, pattern, rx))
            if len(hits) >= 40:
                hits = hits[:40]
                break
        out = "\n".join(hits) or "(no match)"
        trace.append(f"grep({pattern}) -> {len(hits)} hits")
        return out

    reg.register(
        ToolSpec(
            name="read",
            description="Read file lines or list a directory in workspace",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                },
                "required": ["path"],
            },
            mode=ToolExecutionMode.PARALLEL,
            effect=ToolEffect.READ_ONLY,
        ),
        read_tool,
    )
    reg.register(
        ToolSpec(
            name="grep",
            description="Search regex or substring across workspace files",
            parameters={
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string"},
                },
                "required": ["pattern"],
            },
            mode=ToolExecutionMode.PARALLEL,
            effect=ToolEffect.READ_ONLY,
        ),
        grep_tool,
    )


def _valid_regex(pattern: str) -> bool:
    try:
        re.compile(pattern)
        return True
    except re.error:
        return False


def _register_write_edit(
    reg: ToolRegistry, ws: Path, trace: list[str], *, sub_only: str = ""
) -> None:
    allowed = (ws / sub_only).resolve() if sub_only else ws.resolve()
    allowed.mkdir(parents=True, exist_ok=True)

    def write_tool(args: Mapping[str, Any], _ctx: ToolContext) -> str:
        raw = str(args["path"])
        target = _resolve_in_root(ws, raw)
        if allowed not in target.parents and target != allowed:
            raise ValueError(f"writes restricted to {sub_only or 'workspace'}")
        target.parent.mkdir(parents=True, exist_ok=True)
        body = str(args["content"])
        target.write_text(body, encoding="utf-8")
        trace.append(f"write({raw}) -> {len(body)} chars")
        return f"wrote {raw}"

    def edit_tool(args: Mapping[str, Any], _ctx: ToolContext) -> str:
        raw = str(args["path"])
        target = _resolve_in_root(ws, raw)
        if allowed not in target.parents and target != allowed:
            raise ValueError(f"edits restricted to {sub_only or 'workspace'}")
        if not target.is_file():
            raise FileNotFoundError(f"no such file: {raw}")
        old = str(args["old_str"])
        new = str(args["new_str"])
        text = target.read_text(encoding="utf-8")
        count = text.count(old)
        if count != 1:
            raise ValueError(f"old_str matched {count} times in {raw}")
        target.write_text(text.replace(old, new, 1), encoding="utf-8")
        trace.append(f"edit({raw}) -> ok")
        return f"edited {raw}"

    reg.register(
        ToolSpec(
            name="write",
            description="Create or overwrite a file in workspace",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.NON_IDEMPOTENT,
        ),
        write_tool,
    )
    reg.register(
        ToolSpec(
            name="edit",
            description="Replace one exact unique substring in a file",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_str": {"type": "string"},
                    "new_str": {"type": "string"},
                },
                "required": ["path", "old_str", "new_str"],
            },
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.NON_IDEMPOTENT,
        ),
        edit_tool,
    )


def _run_bash_sync(
    cmd: str,
    ws: Path,
    env: dict[str, str],
    timeout: float,
    *,
    wrap_argv: Sequence[str] = (),
) -> str:
    target: str | list[str] = (
        [*wrap_argv, "/bin/sh", "-c", cmd] if wrap_argv else cmd
    )
    proc = subprocess.Popen(
        target,
        shell=not wrap_argv,
        cwd=ws,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return f"rc={proc.returncode}\n{stdout}{stderr}"[:3000]
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        return f"error: timeout after {timeout}s"


def _register_bash(
    reg: ToolRegistry,
    ws: Path,
    trace: list[str],
    *,
    wrap_argv: Sequence[str] = (),
) -> None:
    py_bin = str(Path(sys.executable).parent)
    base_path = "/usr/bin:/bin" if wrap_argv else os.environ.get("PATH", "/usr/bin:/bin")
    ws_bin = ws / "bin"
    path_prefix = f"{ws_bin}:" if (ws_bin / ".rsi_shims").is_file() else ""
    env = {
        "PATH": f"{path_prefix}{py_bin}:{base_path}",
        "HOME": str(ws),
        "TMPDIR": str(ws),
        "CLOUD_WS": str(ws),
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }

    async def bash_tool(args: Mapping[str, Any], _ctx: ToolContext) -> str:
        cmd = str(args["command"])
        timeout = min(60.0, max(1.0, float(args.get("timeout_seconds", 25.0))))
        out = await asyncio.to_thread(
            _run_bash_sync, cmd, ws, env, timeout, wrap_argv=wrap_argv
        )
        trace.append(f"bash({cmd[:120]}) -> {out[:300]}")
        return out

    reg.register(
        ToolSpec(
            name="bash",
            description="Run shell command in workspace directory",
            parameters={
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout_seconds": {"type": "number"},
                },
                "required": ["command"],
            },
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.NON_IDEMPOTENT,
        ),
        bash_tool,
    )


def _register_report(
    reg: ToolRegistry,
    reports: list[dict[str, str]],
    trace: list[str],
    *,
    main_handoff_only: bool = False,
) -> None:
    def report_tool(args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
        status = str(args["status"])
        summary = str(args["summary"])
        target = str(args.get("target", "")).strip()
        if main_handoff_only and (
            status != "handoff" or target in ("", "main")
        ):
            raise ValueError(
                "main may only call report_task for explicit handoff target"
            )
        reports.append({"status": status, "summary": summary, "target": target})
        trace.append(
            f"report_task(status={status}, target={target or 'main'}) "
            f"-> {summary[:160]}"
        )
        return Completed(summary, concludes_turn=True)

    reg.register(
        ToolSpec(
            name="report_task",
            description=(
                "Finish a dispatched task, pause on need_decision/blocked, "
                "or handoff out-of-scope work"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": ["done", "need_decision", "blocked", "handoff"],
                    },
                    "summary": {"type": "string"},
                    "target": {"type": "string"},
                },
                "required": ["status", "summary"],
            },
            mode=ToolExecutionMode.EXCLUSIVE,
            effect=ToolEffect.NON_IDEMPOTENT,
        ),
        report_tool,
    )


class _SelectableRegistry(ToolRegistry):
    """ToolRegistry honoring a per-case tool exclusion set for A/B isolation."""

    def __init__(self, disabled: frozenset[str]) -> None:
        super().__init__()
        self._disabled = disabled

    def register(self, spec: ToolSpec, handler: Any, **kwargs: Any) -> None:
        if spec.name in self._disabled:
            return
        super().register(spec, handler, **kwargs)


_SUITE_ROLE_MAP = {
    "main_collab": "main",
    "main_report": "main",
    "peer_comm_hard": "main",
    "real_repo_bench": "main",
    "cloud_trace": "main",
    "doc_write": "doc_research",
    "peer_comm": "coder",
}


def pack_role_for_specialist(specialist: str) -> str:
    """Map suite-level specialist aliases to the underlying specialist pack."""
    return _SUITE_ROLE_MAP.get(specialist, specialist)


def _resolve_allowed_skills(
    repo_root: Path | None, specialist: str, allowed_skills: Sequence[str] | None
) -> tuple[str, ...]:
    if allowed_skills is not None:
        return tuple(sorted(set(allowed_skills)))
    root = (repo_root or _DEFAULT_REPO_ROOT) / "specialists"
    if not root.is_dir():
        return ()
    from nika.daemon.assembly import ALL_DECLARED_TOOLS
    from nika.skills.packs import load_specialist_packs

    packs = load_specialist_packs(root, available_tools=ALL_DECLARED_TOOLS)
    role = pack_role_for_specialist(specialist)
    pack = packs.get(role)
    return tuple(sorted(pack.skills)) if pack is not None else ()


def _advertised_skills(system_prompt: str) -> list[str]:
    if "Available Skills:" not in system_prompt:
        return []
    section = system_prompt.split("Available Skills:", 1)[1].split("\n\n", 1)[0]
    return re.findall(r"(?m)^- ([a-z0-9][a-z0-9_-]{0,62}):", section)


def _build_tools(
    profile: str,
    ws: Path,
    setup_meta: Mapping[str, str],
    trace: list[str],
    reports: list[dict[str, str]],
    main_state: MainSandboxState,
    *,
    repo_root: Path | None = None,
    skills_dir: Path | None = None,
    allowed_skills: Sequence[str] | None = None,
    disabled_tools: Sequence[str] = (),
    bash_wrap: Sequence[str] = (),
) -> ToolRegistry:
    disabled = frozenset(disabled_tools) | frozenset(
        t.strip() for t in setup_meta.get("disabled_tools", "").split(",") if t.strip()
    )
    reg = _SelectableRegistry(disabled)
    _register_read_grep(reg, ws, trace)
    register_main_skill_view(
        reg,
        repo_root,
        trace,
        main_state,
        skills_dir=skills_dir,
        allowed_skills=allowed_skills,
    )
    if profile == "coder_ws":
        if "write" not in disabled:
            _register_write_edit(reg, ws, trace)
        if "bash" not in disabled:
            _register_bash(reg, ws, trace, wrap_argv=bash_wrap)
        _register_report(reg, reports, trace)
    elif profile == "scratch_ws":
        if "write" not in disabled:
            _register_write_edit(reg, ws, trace, sub_only="scratch")
        if "bash" not in disabled:
            _register_bash(reg, ws, trace, wrap_argv=bash_wrap)
        _register_report(reg, reports, trace)
    elif profile == "readonly_bash":
        if "bash" not in disabled:
            _register_bash(reg, ws, trace, wrap_argv=bash_wrap)
        _register_report(reg, reports, trace)
    elif profile == "doc_research_ws":
        register_wiki_sandbox_tool(reg, ws, trace, main_state.wiki_commits)
        register_feishu_doc_sandbox_tool(reg, ws, trace)
        if "bash" not in disabled:
            _register_bash(reg, ws, trace, wrap_argv=bash_wrap)
        _register_report(reg, reports, trace)
    elif profile == "main_ws":
        from nika.skills.shard_merge import SHARD_MERGE_SPEC, run_shard_merge

        register_wiki_sandbox_tool(reg, ws, trace, main_state.wiki_commits)
        register_main_orch_tools(reg, setup_meta, trace, main_state, ws=ws)

        def _shard_tool(args: Mapping[str, Any], _ctx: ToolContext) -> Any:
            res = run_shard_merge(args, read_roots=(ws,), write_roots=(ws,))
            trace.append(
                f"shard_merge({args.get('action')}, {args.get('dir')}) -> "
                f"{str(res.content)[:180]}"
            )
            return res

        reg.register(SHARD_MERGE_SPEC, _shard_tool)
        if "bash" not in disabled:
            _register_bash(reg, ws, trace, wrap_argv=bash_wrap)
        _register_report(reg, reports, trace, main_handoff_only=True)
    else:
        raise ValueError(f"unknown tool profile: {profile}")
    return reg


def _capture_doc_snapshot(ws: Path, meta: Mapping[str, str]) -> str:
    wiki_spec = meta.get("doc_target_wiki", "")
    if ":" in wiki_spec:
        repo, rel = wiki_spec.split(":", 1)
        root = ws / ("wiki_work" if repo == "work" else "wiki_personal")
        path = root / rel
        if path.is_file():
            return path.read_text(encoding="utf-8")
    feishu_tok = meta.get("doc_target_feishu", "")
    if feishu_tok:
        path = ws / "feishu_docs" / f"{feishu_tok}.md"
        if path.is_file():
            return path.read_text(encoding="utf-8")
    return ""


async def execute_rsi_case(
    case: RsiCase,
    provider: ModelProvider,
    system_prompt: str,
    *,
    max_steps: int = 20,
    turn_timeout: float = 600.0,
    repo_root: Path | None = None,
    skills_dir: Path | None = None,
    allowed_skills: Sequence[str] | None = None,
    sandbox: SandboxProfile | None = None,
) -> tuple[ExecutionArtifacts, ProbeReport]:
    """Run one RsiCase in an isolated workspace and evaluate L1 probes."""
    with tempfile.TemporaryDirectory(prefix=f"rsi-{case.case_id}-") as td:
        base_td = Path(td)
        ws = base_td / "ws"
        ws.mkdir()
        setup_meta = case.setup(ws)
        case_timeout = float(
            setup_meta.get("turn_timeout_seconds", str(turn_timeout))
        )
        case_max_steps = int(setup_meta.get("max_steps", str(max_steps)))
        if case.tool_profile == "peer_comm_live":
            from .comm_harness import execute_comm_case

            root = repo_root or _DEFAULT_REPO_ROOT
            artifacts = await execute_comm_case(
                case,
                provider,
                root,
                ws,
                base_td,
                setup_meta,
                turn_timeout=case_timeout,
            )
            return artifacts, case.verify(ws, artifacts)
        if case.tool_profile == "main_live_sched":
            root = repo_root or _DEFAULT_REPO_ROOT
            artifacts = await execute_live_scheduler_case(
                case,
                provider,
                root,
                ws,
                base_td,
                setup_meta,
                turn_timeout=case_timeout,
            )
            return artifacts, case.verify(ws, artifacts)
        raw_store = SQLiteEventStore(str(base_td / "eval_events.db"))
        store = ProvenanceEventStore(raw_store)
        trace: list[str] = []
        reports: list[dict[str, str]] = []
        main_state = MainSandboxState([], [], [], [], [])
        visible_skills = _resolve_allowed_skills(
            repo_root, case.specialist, allowed_skills
        )
        advertised = _advertised_skills(system_prompt)
        tools = _build_tools(
            case.tool_profile,
            ws,
            setup_meta,
            trace,
            reports,
            main_state,
            repo_root=repo_root,
            skills_dir=skills_dir,
            allowed_skills=visible_skills,
            disabled_tools=sandbox.disabled_tools if sandbox else (),
            bash_wrap=bash_wrapper_for(sandbox, ws) if sandbox else (),
        )
        collector = _MessageCollector()
        loop = AgentLoop()
        cfg = LoopConfig(
            system_prompt=system_prompt, max_steps=case_max_steps
        )
        turns_out: list[dict[str, Any]] = []
        flat_replies: list[str] = []
        try:
            for idx, prompt in enumerate(case.turns, 1):
                before_msg = len(collector.messages)
                before_rep = len(reports)
                try:
                    outcome = await asyncio.wait_for(
                        loop.run(
                            TurnContext(
                                session_id=f"rsi_{case.case_id}",
                                initial_input=prompt,
                                config=cfg,
                                store=store,
                                provider=provider,
                                tools=tools,
                                delivery=collector,
                            )
                        ),
                        timeout=case_timeout,
                    )
                    status_str = str(outcome.status)
                    err_str = outcome.error
                except TimeoutError:
                    status_str = "timeout"
                    err_str = f"turn timed out after {case_timeout:g}s"
                texts = [m.content for m in collector.messages[before_msg:]]
                if not texts and len(reports) > before_rep:
                    texts = [r["summary"] for r in reports[before_rep:]]
                flat_replies.append("\n".join(texts))
                turns_out.append(
                    {
                        "turn": idx,
                        "user": prompt,
                        "assistant": texts,
                        "status": status_str,
                        "error": err_str,
                    }
                )
            merged_meta = dict(setup_meta)
            merged_meta["exposed_tools"] = ",".join(
                sorted(spec.name for spec in tools.catalog())
            )
            merged_meta["wiki_commits"] = "|".join(main_state.wiki_commits)
            merged_meta["pocket_calls_count"] = str(
                len(main_state.pocket_calls)
            )
            merged_meta["session_calls_count"] = str(
                len(main_state.session_calls)
            )
            merged_meta["dispatch_steps_json"] = json.dumps(
                main_state.dispatch_steps
            )
            merged_meta["team_ctl_calls_json"] = json.dumps(
                main_state.team_ctl_calls, ensure_ascii=False
            )
            merged_meta["skill_view_calls_json"] = json.dumps(
                main_state.skill_view_calls, ensure_ascii=False
            )
            merged_meta["skill_view_denied_json"] = json.dumps(
                main_state.skill_view_denied, ensure_ascii=False
            )
            merged_meta["skill_allowed_json"] = json.dumps(
                list(visible_skills), ensure_ascii=False
            )
            merged_meta["skill_advertised_json"] = json.dumps(
                advertised, ensure_ascii=False
            )
            merged_meta["isolation_mode"] = (
                sandbox.mode if sandbox else "trusted_benchmark"
            )
            merged_meta["isolation_disabled_tools"] = (
                ",".join(sandbox.disabled_tools) if sandbox else ""
            )
            doc_snap = _capture_doc_snapshot(ws, setup_meta)
            if doc_snap:
                merged_meta["written_doc_snapshot"] = doc_snap
            artifacts = ExecutionArtifacts(
                turns=tuple(turns_out),
                flat_replies=tuple(flat_replies),
                tool_trace=tuple(trace),
                reports=tuple(reports),
                dispatch_calls=tuple(main_state.dispatch_calls),
                consult_calls=tuple(main_state.consult_calls),
                setup_meta=merged_meta,
            )
            probe_report = await asyncio.to_thread(case.verify, ws, artifacts)
            return artifacts, probe_report
        finally:
            raw_store.close()
