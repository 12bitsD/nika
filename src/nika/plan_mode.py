"""Backend-enforced read-only Plan Mode (#17).

Two independent gates:
- Catalog filtering in scheduler._assemble_runtime_and_config (presentation).
- This guard hook, evaluated for EVERY tool call (incl. MCP/extension tools and
  dispatch/handoff children), so plan mode cannot be bypassed by refining
  statically READ_ONLY tools (session_ctl.rename/fork, pocket.todo.delete,
  schedule_ctl.create) or by shell metacharacters.
"""

from __future__ import annotations

import json
import logging
import shlex
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolSpec,
    ValidatedCall,
)
from nextloop import ToolCall as NextToolCall

from .tools import NikaToolRuntime, PreToolHook

if TYPE_CHECKING:
    from .db import NikaLedger

logger = logging.getLogger(__name__)

PLAN_BLOCKED_TOOLS = frozenset({"write", "edit", "git_host_push"})

PLAN_ALLOWED_ORCHESTRATION = frozenset(
    {"submit_plan", "report_task", "consult_peer", "dispatch_task", "message_peer"}
)

_PLAN_DENY_MSG = (
    "计划模式为只读：工具 '{name}' 可能修改状态。请先 submit_plan 并等待批准。"
)

_READERS = frozenset(
    {"ls", "cat", "head", "tail", "wc", "pwd", "stat", "file", "du", "df"}
)
_GIT_SUBCOMMANDS = frozenset(
    {
        "status",
        "diff",
        "log",
        "show",
        "grep",
        "ls-files",
        "ls-tree",
        "rev-parse",
        "blame",
        "describe",
        "shortlog",
        "tag",
        "branch",
        "remote",
    }
)
_GIT_GLOBAL_DENY = (
    "-c",
    "-C",
    "--git-dir",
    "--work-tree",
    "--exec-path",
    "-p",
    "--paginate",
    "--no-index",
    "--ext-diff",
    "--textconv",
)
_GIT_REF_LIST_ALLOW = frozenset(
    {
        "--list",
        "-l",
        "-a",
        "--all",
        "-r",
        "--remotes",
        "--show-current",
        "--contains",
        "--merged",
        "--no-merged",
        "-n",
        "-v",
        "--verbose",
        "--sort",
        "--format",
        "--no-color",
        "--color",
        "--column",
        "--no-column",
        "-q",
        "--quiet",
        "--ignore-case",
        "-i",
    }
)
_GIT_REF_DENY = (
    "-d",
    "-D",
    "-m",
    "-M",
    "-c",
    "-C",
    "-f",
    "-F",
    "-s",
    "-u",
    "--delete",
    "--move",
    "--copy",
    "--force",
    "--annotate",
    "--file",
    "--message",
    "--sign",
    "--local-user",
    "--set-upstream-to",
    "--unset-upstream",
    "--add",
    "--remove",
    "--edit-description",
)
_GIT_TEXT_DENY = ("--output", "-o", "--ext-diff", "--textconv", "--no-index")
_FIND_DENY = (
    "-delete",
    "-exec",
    "-execdir",
    "-ok",
    "-okdir",
    "-fprint",
    "-fprintf",
    "-fls",
)
_JQ_DENY = (
    "-f",
    "--from-file",
    "--rawfile",
    "--slurpfile",
    "--argfile",
    "--run-tests",
)
_RG_DENY_PREFIX = ("--pre", "--pre-glob", "--hostname-bin")

_FORBIDDEN_SHELL = ("|", "&", ";", "<", ">", "`", "$(", "${", "\n", "\r")


def _scan_shell(command: str) -> tuple[bool, bool]:
    """Return (has_operator, has_expansion) with POSIX quote-state tracking.

    Single quotes are literal; double quotes neutralize | & ; < > but still
    allow backticks and $(...) / ${...} expansion, so those are rejected too.
    """
    single = False
    double = False
    escaped = False
    i = 0
    while i < len(command):
        ch = command[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if ch == "\\" and not single:
            escaped = True
            i += 1
            continue
        if ch == "'" and not double:
            single = not single
            i += 1
            continue
        if ch == '"' and not single:
            double = not double
            i += 1
            continue
        if not single and not double:
            if ch in ("|", "&", ";", "<", ">", "\n", "\r"):
                return True, True
        if not single and ch == "`":
            return True, True
        if not single and ch == "$" and i + 1 < len(command):
            if command[i + 1] in ("(", "{"):
                return True, True
        i += 1
    if single or double:
        return True, True
    return False, False


def _deny(command: str) -> tuple[bool, str]:
    return False, (
        "计划模式为只读：命令 '"
        + command.strip()[:120]
        + "' 可能修改状态。请使用只读命令（如 rg/git status/git diff），"
        "或将该命令写入 submit_plan 的验证步骤，待批准后再执行。"
    )


def _basename(argv0: str) -> str:
    return argv0.rsplit("/", 1)[-1]


def _has_any(args: list[str], needles: tuple[str, ...]) -> bool:
    return any(arg in needles for arg in args)


def _has_prefix(args: list[str], prefixes: tuple[str, ...]) -> bool:
    return any(
        arg == prefix or arg.startswith(prefix + "=")
        for arg in args
        for prefix in prefixes
    )


def _split_git_subcommand(rest: list[str]) -> tuple[str, list[str]]:
    """Return (subcommand, args_after_subcommand), skipping global flags."""
    i = 0
    while i < len(rest):
        arg = rest[i]
        if not arg.startswith("-"):
            return arg, rest[i + 1 :]
        if arg in ("--color", "--no-color", "--no-pager", "--no-optional-locks"):
            i += 1
            continue
        return "", []
    return "", []


def _git_remote_readonly(sub_args: list[str]) -> bool:
    if not sub_args:
        return True
    if sub_args in (["-v"], ["--verbose"]):
        return True
    return bool(
        len(sub_args) == 2
        and sub_args[0] in ("get-url", "show")
        and not sub_args[1].startswith("-")
    )


def _git_ref_readonly(sub: str, sub_args: list[str]) -> bool:
    if _has_prefix(sub_args, _GIT_REF_DENY):
        return False
    if sub == "tag" and _has_prefix(sub_args, ("-a", "--annotate")):
        return False
    value_flags = {"--sort", "--format", "--contains", "--merged", "--no-merged", "-n"}
    i = 0
    while i < len(sub_args):
        arg = sub_args[i]
        if arg == "--":
            return i + 1 == len(sub_args)
        base = arg.split("=", 1)[0]
        if base not in _GIT_REF_LIST_ALLOW:
            return False
        if base in value_flags and "=" not in arg:
            if base in ("--contains", "--merged", "--no-merged") and i + 1 < len(sub_args):
                i += 2
                continue
            if base in ("--sort", "--format"):
                if i + 1 >= len(sub_args):
                    return False
                i += 2
                continue
        i += 1
    return True


def _git_readonly(args: list[str]) -> bool:
    rest = args[1:]
    if _has_prefix(rest, _GIT_GLOBAL_DENY):
        return False
    sub, sub_args = _split_git_subcommand(rest)
    if sub not in _GIT_SUBCOMMANDS:
        return False
    if sub == "remote":
        return _git_remote_readonly(sub_args)
    if sub in ("branch", "tag"):
        return _git_ref_readonly(sub, sub_args)
    return not (
        sub in ("diff", "log", "show") and _has_prefix(rest, _GIT_TEXT_DENY)
    )


def classify_plan_bash(command: str) -> tuple[bool, str]:
    """Fail-closed structural read-only check for Plan Mode bash commands."""
    if "\x00" in command:
        return _deny(command)
    stripped = command.strip()
    if not stripped:
        return _deny(command)
    if any(_scan_shell(command)):
        return _deny(command)
    try:
        argv = shlex.split(command, posix=True)
    except ValueError:
        return _deny(command)
    if not argv:
        return _deny(command)
    name = _basename(argv[0])
    rest = argv[1:]
    if name == "git":
        return (True, "") if _git_readonly(argv) else _deny(command)
    if name == "find":
        return (True, "") if not _has_prefix(rest, _FIND_DENY) else _deny(command)
    if name in ("rg", "grep"):
        return (True, "") if not _has_prefix(rest, _RG_DENY_PREFIX) else _deny(command)
    if name == "jq":
        return (True, "") if not _has_prefix(rest, _JQ_DENY) else _deny(command)
    if name in _READERS:
        if _has_prefix(rest, ("-o", "--output", "--log")):
            return _deny(command)
        if name == "tail" and _has_prefix(rest, ("-f", "-F", "--follow")):
            return _deny(command)
        if name == "du" and _has_prefix(rest, ("--files0-from",)):
            return _deny(command)
        if name == "file" and _has_prefix(rest, ("-f", "--files-from")):
            return _deny(command)
        return True, ""
    return _deny(command)


_PLAN_CACHE: dict[str, tuple[str, bool]] = {}
_PLAN_CACHE_MAX = 256
_TASK_TAINTS: dict[str, bool] = {}


def record_task_plan_taint(task_id: str, tainted: bool) -> None:
    """Record synchronous task taint for OutermostToolRuntime catalog hiding."""
    if not task_id:
        return
    if len(_TASK_TAINTS) >= _PLAN_CACHE_MAX:
        _TASK_TAINTS.pop(next(iter(_TASK_TAINTS)), None)
    _TASK_TAINTS[task_id] = bool(tainted)


def is_task_tainted(task_id: str) -> bool:
    """Synchronous taint lookup populated when a task runtime is assembled."""
    return bool(_TASK_TAINTS.get(task_id, False))


def invalidate_plan_cache(session_id: str | None = None) -> None:
    """Drop cached plan-mode lookups after a mode flip or scope refresh."""
    if session_id is None:
        _PLAN_CACHE.clear()
        return
    _PLAN_CACHE.pop(session_id, None)


async def is_session_in_plan(
    ledger: NikaLedger, runtime: NikaToolRuntime, session_id: str
) -> bool:
    """Resolve plan mode from task taint or the owning thread's execution_mode."""
    identity = runtime.get_identity(session_id)
    if identity is None:
        return False
    cached = _PLAN_CACHE.get(session_id)
    if cached is not None and cached[0] == identity.task_id:
        return cached[1]
    in_plan = False
    task = await ledger.get_task(identity.task_id)
    if task is not None and task.plan_taint:
        in_plan = True
    elif task is not None:
        mode = await ledger.get_thread_execution_mode(task.thread_key)
        in_plan = mode == "plan"
    if len(_PLAN_CACHE) >= _PLAN_CACHE_MAX:
        _PLAN_CACHE.pop(next(iter(_PLAN_CACHE)), None)
    _PLAN_CACHE[session_id] = (identity.task_id, in_plan)
    return in_plan


def make_plan_guard(
    ledger: NikaLedger, runtime: NikaToolRuntime
) -> PreToolHook:
    """Build the built-in pre_tool guard enforcing read-only Plan Mode."""

    async def _guard(
        tool_name: str,
        arguments: Mapping[str, Any],
        session_id: str,
        specialist: str,
    ) -> tuple[bool, str]:
        if not await is_session_in_plan(ledger, runtime, session_id):
            return True, ""
        if tool_name == "bash":
            command = str(arguments.get("command") or "")
            return classify_plan_bash(command)
        if tool_name in PLAN_ALLOWED_ORCHESTRATION:
            return True, ""
        spec = next(
            (s for s in runtime.catalog() if s.name == tool_name), None
        )
        if spec is None:
            return False, _PLAN_DENY_MSG.format(name=tool_name)
        call = NextToolCall(
            call_id="plan_guard",
            name=tool_name,
            arguments=json.dumps(dict(arguments), ensure_ascii=False),
            operation_id="plan_guard",
        )
        refined = runtime.refine_calls(
            (ValidatedCall(call=call, spec=spec, arguments=arguments),)
        )[0]
        if refined.spec.effect != ToolEffect.READ_ONLY:
            return False, _PLAN_DENY_MSG.format(name=tool_name)
        return True, ""

    return _guard


async def _submit_plan_impl(
    runtime: NikaToolRuntime,
    ledger: NikaLedger,
    args: Mapping[str, Any],
    ctx: ToolContext,
) -> Completed:
    identity = runtime.get_identity(ctx.session_id)
    if identity is None or not identity.task_id:
        return Completed("submit_plan requires an active task session", is_error=True)
    goal = str(args.get("goal") or "").strip()
    steps = args.get("steps") or []
    if not goal or not isinstance(steps, list) or not steps:
        return Completed("submit_plan requires non-empty goal and steps[]", is_error=True)
    plan: dict[str, Any] = {
        "title": str(args.get("title") or "")[:120],
        "background": str(args.get("background") or "")[:4000],
        "goal": goal[:2000],
        "files": [str(f)[:300] for f in list(args.get("files") or [])][:50],
        "steps": [str(s)[:600] for s in list(steps)][:20],
        "verification": [
            str(s)[:600]
            for s in list(args.get("verification") or [])
        ][:20],
        "risks": [str(s)[:600] for s in list(args.get("risks") or [])][:20],
    }
    watch = args.get("watch")
    if isinstance(watch, Mapping):
        plan["watch"] = {
            "wake_interval_sec": int(watch.get("wake_interval_sec") or 0),
            "match": str(watch.get("match") or "true"),
            "until": str(watch.get("until") or "false"),
        }
    ok = await ledger.mark_task_plan_pending(
        identity.task_id, json.dumps(plan, ensure_ascii=False)
    )
    if not ok:
        return Completed("No active task found for submit_plan", is_error=True)
    return Completed("计划已提交，等待用户拍板。")


SUBMIT_PLAN_SPEC = ToolSpec(
    name="submit_plan",
    description=(
        "在计划模式下提交结构化实施计划（背景/目标/涉及文件/步骤/验证/风险），"
        "等待用户批准后开始执行。可选 watch 字段用于定时盯盘计划。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "background": {"type": "string"},
            "goal": {"type": "string"},
            "files": {"type": "array", "items": {"type": "string"}},
            "steps": {"type": "array", "items": {"type": "string"}},
            "verification": {"type": "array", "items": {"type": "string"}},
            "risks": {"type": "array", "items": {"type": "string"}},
            "watch": {"type": "object"},
        },
        "required": ["goal", "steps"],
        "additionalProperties": False,
    },
    effect=ToolEffect.NON_IDEMPOTENT,
)


def register_plan_tools(runtime: NikaToolRuntime, ledger: NikaLedger) -> None:
    """Register submit_plan and the built-in read-only Plan guard hook."""

    async def _submit(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        return await _submit_plan_impl(runtime, ledger, args, ctx)

    runtime.plan_ledger = ledger  # type: ignore[attr-defined]
    runtime.plan_taint_for_task = is_task_tainted
    runtime.register(SUBMIT_PLAN_SPEC, _submit)
    runtime.add_guard_hook(make_plan_guard(ledger, runtime))
