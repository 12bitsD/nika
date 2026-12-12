"""Backend-enforced Watch autonomy guard (read_only / pr_only / full)."""

from __future__ import annotations

import json
import os
import re
import shlex
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from nextloop import ToolCall as NextToolCall
from nextloop import ToolEffect, ValidatedCall

from .contracts import ApprovalScope
from .plan_mode import check_readonly_bash
from .tools import NikaToolRuntime, PreToolHook

if TYPE_CHECKING:
    from .db import NikaLedger

WATCH_SELF_TOOLS = frozenset(
    {
        "report_task",
        "consult_peer",
        "dispatch_task",
        "message_peer",
        "submit_plan",
    }
)
WATCH_SAFE_ACTIONS = frozenset({"checkpoint", "claim_work", "status", "list"})

_WATCH_CACHE: dict[str, tuple[str, str, str]] = {}
_WATCH_CACHE_MAX = 256


def invalidate_watch_cache(session_id: str | None = None) -> None:
    """Drop cached watch autonomy lookups (on spec update or test reset)."""
    if session_id is None:
        _WATCH_CACHE.clear()
        return
    _WATCH_CACHE.pop(session_id, None)


async def resolve_session_watch(
    ledger: NikaLedger, runtime: NikaToolRuntime, session_id: str
) -> tuple[str, str]:
    """Resolve (watch_id, autonomy) for the active task on session_id."""
    identity = runtime.get_identity(session_id)
    if identity is None or not identity.task_id:
        return "", ""
    cached = _WATCH_CACHE.get(session_id)
    if cached is not None and cached[0] == identity.task_id:
        return cached[1], cached[2]
    task = await ledger.get_task(identity.task_id)
    wid = task.watch_id if task is not None else None
    autonomy = ""
    if wid:
        watch = await ledger.get_watch(wid)
        if watch is not None:
            planning = watch.state == "planning" or (
                task is not None and task.plan_taint
            )
            autonomy = "read_only" if planning else watch.autonomy
    if len(_WATCH_CACHE) >= _WATCH_CACHE_MAX:
        _WATCH_CACHE.pop(next(iter(_WATCH_CACHE)), None)
    _WATCH_CACHE[session_id] = (identity.task_id, wid or "", autonomy)
    return wid or "", autonomy


def _split_shell_segments(command: str) -> list[str] | None:
    """Split on unquoted shell separators; None if expansions/quotes unsafe."""
    segments: list[str] = []
    buf: list[str] = []
    single = False
    double = False
    escaped = False
    i = 0
    while i < len(command):
        ch = command[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and not single:
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if ch == "'" and not double:
            single = not single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not single:
            double = not double
            buf.append(ch)
            i += 1
            continue
        if not single and ch == "`":
            return None
        if not single and ch == "$" and i + 1 < len(command):
            if command[i + 1] in ("(", "{"):
                return None
        if not single and not double and ch in ("|", "&", ";", "\n", "\r"):
            segments.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if single or double or escaped:
        return None
    segments.append("".join(buf))
    return [s for s in (seg.strip() for seg in segments) if s]


def _gh_api_mutates(rest: list[str]) -> bool:
    method = ""
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg in ("-X", "--method") and i + 1 < len(rest):
            method = rest[i + 1].upper()
            i += 2
            continue
        if arg.startswith("--method="):
            method = arg.split("=", 1)[1].upper()
        elif arg.startswith("-X") and len(arg) > 2:
            method = arg[2:].upper()
        elif arg in ("-f", "--field", "-F", "--raw-field", "--input"):
            if not method:
                method = "POST"
        i += 1
    return method in {"POST", "PUT", "PATCH", "DELETE"}


_GIT_VALUE_FLAGS = frozenset(
    {"-C", "--git-dir", "--work-tree", "--namespace", "--super-prefix"}
)
_GH_VALUE_FLAGS = frozenset({"--repo", "-R"})


def _strip_global_flags(
    rest: list[str], value_flags: frozenset[str]
) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--":
            out.extend(rest[i:])
            break
        if arg in value_flags:
            i += 2
            continue
        if arg.startswith("-") and (
            any(arg.startswith(f + "=") for f in value_flags)
            or (arg.startswith("-R") and "-R" in value_flags and len(arg) > 2)
        ):
            i += 1
            continue
        out.append(arg)
        i += 1
    return out


def _segment_denied(argv: list[str]) -> str:
    name = argv[0].rsplit("/", 1)[-1]
    rest = argv[1:]
    if name in ("sh", "bash", "dash", "zsh") and "-c" in rest:
        idx = rest.index("-c")
        if idx + 1 < len(rest):
            ok, msg = classify_pr_only_bash(rest[idx + 1])
            if not ok:
                return msg
    if name == "git":
        if any(
            a == "-c"
            or a.startswith("-c")
            or a.startswith("--config-env")
            or a.startswith("--exec-path")
            for a in rest
        ):
            return "Watch pr_only 模式禁止 git -c/--config-env/--exec-path 注入。"
        cleaned = _strip_global_flags(rest, _GIT_VALUE_FLAGS)
        sub = next((a for a in cleaned if not a.startswith("-")), "")
        if sub == "push":
            return (
                "Watch pr_only 模式禁止直接 git push；请使用 git_host_push "
                "并显式指定 branch='nika/<watch_id>/<topic>'。"
            )
    if name == "gh":
        gh_args = _strip_global_flags(rest, _GH_VALUE_FLAGS)
        if len(gh_args) >= 2:
            group, action = gh_args[0], gh_args[1]
            tail = gh_args[2:]
            if group == "pr" and action in ("merge", "close", "ready"):
                return (
                    f"Watch pr_only 模式禁止 gh pr {action}，请先向用户申请批准。"
                )
            if group == "issue" and action in ("close", "delete"):
                return (
                    f"Watch pr_only 模式禁止 gh issue {action}，"
                    "请先向用户申请批准。"
                )
            if group == "pr" and action == "create":
                draft_ok = "--draft" in tail or "--draft=true" in tail
                no_draft = any(
                    a.startswith("--draft=") and a != "--draft=true"
                    for a in tail
                ) or "--no-draft" in tail
                if not draft_ok or no_draft:
                    return "Watch pr_only 模式只允许创建 Draft PR（请加 --draft）。"
        if gh_args and gh_args[0] == "api":
            if _gh_api_mutates(gh_args[1:]):
                return "Watch pr_only 模式禁止 gh api 写请求，请先向用户申请批准。"
    return ""


_WATCH_STRIP_ENV = frozenset(
    {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GH_CONFIG_DIR",
        "SSH_AUTH_SOCK",
        "GIT_SSH_COMMAND",
        "GIT_SSH",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_CONFIG_COUNT",
        "GIT_EXEC_PATH",
    }
)


def isolated_watch_env(
    base_env: Mapping[str, Any], gh_config_dir: str
) -> dict[str, str]:
    """Strip VCS/SSH credentials and isolate gh/git config for Watch bash."""
    env = {
        str(k): str(v)
        for k, v in base_env.items()
        if k not in _WATCH_STRIP_ENV
        and not k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }
    env.update(
        {
            "GH_CONFIG_DIR": gh_config_dir,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_COUNT": "0",
            "GIT_TERMINAL_PROMPT": "0",
        }
    )
    return env


def classify_pr_only_bash(command: str) -> tuple[bool, str]:
    """Allow local workspace bash but veto push/merge/close mutations."""
    if "\x00" in command or not command.strip():
        return False, "Empty or invalid command"
    segments = _split_shell_segments(command)
    if segments is None:
        return False, "Watch pr_only 模式禁止命令替换或未闭合引号。"
    for seg in segments:
        try:
            argv = shlex.split(seg, posix=True)
        except ValueError:
            return False, "Invalid shell quoting"
        if not argv:
            continue
        denied = _segment_denied(argv)
        if denied:
            return False, denied
    return True, ""


def validate_watch_push(
    watch_id: str, args: Mapping[str, Any]
) -> tuple[bool, str]:
    """Allow git_host_push only to origin nika/<watch_id>/<topic>."""
    remote = str(args.get("remote", "origin")).strip() or "origin"
    branch = str(args.get("branch", "")).strip()
    if remote != "origin":
        return False, "Watch pr_only 只允许推送到 origin。"
    pattern = rf"^nika/{re.escape(watch_id)}/[A-Za-z0-9._-]+$"
    if not re.fullmatch(pattern, branch) or branch.endswith(".lock"):
        return False, (
            "Watch pr_only 要求显式指定 branch="
            f"'nika/{watch_id}/<topic>'（禁止 HEAD/refspec/强推符号）。"
        )
    return True, ""


def make_watch_guard(
    ledger: NikaLedger, runtime: NikaToolRuntime
) -> PreToolHook:
    """Build the pre_tool guard enforcing Watch autonomy levels."""

    async def _guard(
        tool_name: str,
        arguments: Mapping[str, Any],
        session_id: str,
        specialist: str,
    ) -> tuple[bool, str]:
        del specialist
        wid, autonomy = await resolve_session_watch(ledger, runtime, session_id)
        if not wid or autonomy == "full":
            return True, ""
        if tool_name == "watch_ctl":
            action = str(arguments.get("action") or "")
            if action not in WATCH_SAFE_ACTIONS:
                return False, "Watch 运行期间只允许 checkpoint/claim_work/status/list。"
            return True, ""
        if autonomy == "read_only":
            if tool_name == "bash":
                return await check_readonly_bash(runtime, arguments, session_id)
            if tool_name in WATCH_SELF_TOOLS:
                return True, ""
            spec = next(
                (s for s in runtime.catalog() if s.name == tool_name), None
            )
            if spec is None:
                return False, f"Watch read_only 模式禁止工具 '{tool_name}'。"
            call = NextToolCall(
                call_id="watch_guard",
                name=tool_name,
                arguments=json.dumps(dict(arguments), ensure_ascii=False),
                operation_id="watch_guard",
            )
            refined = runtime.refine_calls(
                (ValidatedCall(call=call, spec=spec, arguments=arguments),)
            )[0]
            if refined.spec.effect != ToolEffect.READ_ONLY:
                return False, f"Watch read_only 模式禁止写工具 '{tool_name}'。"
            return True, ""
        if autonomy == "pr_only":
            if tool_name == "bash":
                return classify_pr_only_bash(
                    str(arguments.get("command") or "")
                )
            if tool_name == "git_host_push":
                ok, msg = validate_watch_push(wid, arguments)
                if not ok:
                    return False, msg
                runtime.grant_approval(
                    session_id, ApprovalScope.GIT_HOST_PUSH.value, uses=1
                )
                return True, ""
            if tool_name in ("tool_admin", "tool_manage"):
                return False, "Watch pr_only 模式禁止修改工具授权。"
        return True, ""

    return _guard
