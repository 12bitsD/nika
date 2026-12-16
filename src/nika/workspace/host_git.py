"""Approval-gated host-side Git push helper."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from nika.contracts import ApprovalScope
from nika.core.tools import NikaToolRuntime
from nika.proc import BoundedProcessResult, run_bounded_process

from .workspace import _sanitize_env, resolve_read_path

_REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_GIT_REF_FORBIDDEN_RE = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]")
_GIT_REF_SPECIAL_RE = re.compile(r"\.\.|@\{")
_GIT_REF_PART_RE = re.compile(r"^(?!\.)(?!.*\.lock$).+$")
GIT_HOST_PUSH_SPEC = ToolSpec(
    name="git_host_push",
    description="在宿主机执行受控 git push，需管理员授权",
    parameters={
        "type": "object",
        "properties": {
            "repo_path": {
                "type": "string",
                "minLength": 1,
                "description": "工作区内的仓库路径",
            },
            "remote": {
                "type": "string",
                "description": "远端名称，默认 origin",
            },
            "branch": {"type": "string", "description": "分支名，默认 HEAD"},
        },
        "required": ["repo_path"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)


def _valid_git_remote(remote: str) -> bool:
    return (
        bool(_REMOTE_NAME_RE.fullmatch(remote))
        and not remote.startswith("-")
        and remote not in (".", "..")
    )


def _valid_git_ref(branch: str) -> bool:
    if not branch or branch == "@" or branch.startswith("-"):
        return False
    if branch.endswith(("/", ".")):
        return False
    if _GIT_REF_SPECIAL_RE.search(branch) or _GIT_REF_FORBIDDEN_RE.search(
        branch
    ):
        return False
    return all(
        _GIT_REF_PART_RE.fullmatch(part) for part in branch.split("/")
    )


def _push_completed(
    res: BoundedProcessResult, remote: str, branch: str
) -> Completed:
    if res.cancelled:
        return Completed("Command cancelled", is_error=True)
    if res.timed_out:
        return Completed("Command timed out after 60.0s", is_error=True)
    combined = f"{res.stdout}\n{res.stderr}".strip()
    returncode = res.returncode if res.returncode is not None else -1
    return Completed(
        combined or f"git push {remote} {branch} ok",
        is_error=(returncode != 0),
    )


def register_host_git_tools(
    runtime: NikaToolRuntime,
    *,
    workspace_roots: Sequence[Path],
    base_env: Mapping[str, str] | None = None,
) -> None:
    """Register the approval-gated host Git push helper."""
    roots = tuple(workspace_roots)
    source_env = base_env if base_env is not None else os.environ

    async def _git_host_push(
        args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        repo_raw = str(args["repo_path"])
        remote = str(args.get("remote", "origin")).strip() or "origin"
        branch = str(args.get("branch", "HEAD")).strip() or "HEAD"
        if not roots:
            return Completed(
                "git_host_push requires at least one workspace root.",
                is_error=True,
            )
        if not _valid_git_remote(remote):
            return Completed(f"Invalid git remote: {remote}", is_error=True)
        if not _valid_git_ref(branch):
            return Completed(f"Invalid git ref: {branch}", is_error=True)
        target = resolve_read_path(repo_raw, roots)
        if not runtime.consume_approval(
            ctx.session_id, ApprovalScope.GIT_HOST_PUSH
        ):
            return Completed(
                f"[NEED_DECISION] git_host_push to {remote}/{branch} for "
                f"'{repo_raw}' requires a server-side owner approval grant "
                "after need_decision confirmation.",
                is_error=True,
            )
        env = _sanitize_env(source_env)
        if "SSH_AUTH_SOCK" in source_env:
            env["SSH_AUTH_SOCK"] = source_env["SSH_AUTH_SOCK"]
        res = await run_bounded_process(
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "push",
                "--no-verify",
                "--",
                remote,
                branch,
            ],
            max_seconds=60.0,
            cancel=ctx.cancel,
            cwd=target,
            env=env,
        )
        return _push_completed(res, remote, branch)

    runtime.register(GIT_HOST_PUSH_SPEC, _git_host_push)
