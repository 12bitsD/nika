"""lark-cli dual-identity tool wrapper with allowlists, auth check & read-back.

Spec / Ownership:
- Wraps local `lark-cli` (Bot + User identities) with structured JSON parsing
  matching Spike B (`{"ok": true|false, ...}` and exit code 3 auth expiry).
- Enforces strict permission split: `lark_read` (read-only for main) vs
  `lark_full` (full suite for doc_research) with high-risk write interception
  (delete / overwrite / permission) and mandatory post-write read-back check.
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from .tools import NikaToolRuntime

READ_ONLY_VERBS = frozenset(
    {
        "get",
        "list",
        "search",
        "read",
        "info",
        "meta",
        "status",
        "retrieve",
        "batch_query",
        "+agenda",
        "+chat-list",
        "+chat-search",
        "+chat-messages-list",
        "+chat-members-list",
        "+messages-search",
        "+messages-mget",
        "+threads-messages-list",
        "+fetch",
        "+get",
    }
)

HIGH_RISK_TOKENS = frozenset(
    {
        "delete",
        "remove",
        "drop",
        "overwrite",
        "replace_all",
        "permission",
        "transfer",
        "disband",
        "purge",
    }
)


@dataclass(frozen=True)
class CliResult:
    """Normalized subprocess result from invoking lark-cli."""

    returncode: int
    stdout: str
    stderr: str


LarkCliRunner = Callable[[Sequence[str]], Awaitable[CliResult]]


async def _default_lark_cli_runner(args: Sequence[str]) -> CliResult:
    env = dict(os.environ)
    env["LARK_CLI_NO_PROXY_WARN"] = "1"
    proc = await asyncio.create_subprocess_exec(
        "lark-cli",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=30.0)
    return CliResult(
        returncode=int(proc.returncode or 0),
        stdout=out_b.decode("utf-8", errors="replace").strip(),
        stderr=err_b.decode("utf-8", errors="replace").strip(),
    )


def _is_read_only_command(args: Sequence[str]) -> bool:
    if not args:
        return False
    low = [a.lower().strip() for a in args if a.strip()]
    if low[0] == "api":
        return len(low) >= 2 and low[1] == "get"
    if any(tok in HIGH_RISK_TOKENS for tok in low):
        return False
    return any(tok in READ_ONLY_VERBS for tok in low)


def _is_high_risk_command(args: Sequence[str]) -> bool:
    low = " ".join(a.lower() for a in args)
    if "api delete" in low or "api put" in low:
        return True
    tokens = {
        part
        for arg in args
        for part in arg.lower().replace("-", "_").replace(".", "_").split("_")
    }
    return bool(tokens & HIGH_RISK_TOKENS)


def _parse_lark_response(res: CliResult) -> tuple[bool, dict[str, Any]]:
    raw = res.stdout or res.stderr
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            ok = res.returncode == 0 and parsed.get("ok") is not False
            return ok, parsed
    except ValueError as exc:
        return res.returncode == 0, {
            "raw": raw[:2000],
            "returncode": res.returncode,
            "parse_error": str(exc),
        }
    return res.returncode == 0, {
        "raw": raw[:2000],
        "returncode": res.returncode,
    }


def _format_auth_failure(parsed: Mapping[str, Any]) -> str | None:
    err = parsed.get("error")
    if not isinstance(err, Mapping):
        return None
    err_type = str(err.get("type", "")).lower()
    if err_type not in ("authentication", "config"):
        return None
    subtype = str(err.get("subtype", "expired"))
    msg = str(err.get("message", "lark-cli credential error"))
    hint = str(
        err.get("hint")
        or "Run `lark-cli auth login --recommend` on host to renew User token."
    )
    return (
        f"[LARK_AUTH_REQUIRED:{subtype}] {msg}\n"
        f"Renewal action: {hint}"
    )


def _build_cli_args(
    args: Mapping[str, Any], *, default_identity: str
) -> list[str]:
    raw_cmd = args.get("args")
    if not isinstance(raw_cmd, list) or not raw_cmd:
        raise ValueError("args must be a non-empty list of strings")
    cmd = [str(x).strip() for x in raw_cmd if str(x).strip()]
    if not cmd:
        raise ValueError("args must contain non-empty tokens")
    identity = str(args.get("identity") or default_identity).strip().lower()
    if identity not in ("user", "bot", "auto"):
        raise ValueError(f"Unsupported lark identity: {identity}")
    if "--as" not in cmd:
        cmd.extend(["--as", identity])
    return cmd


LARK_READ_SPEC = ToolSpec(
    name="lark_read",
    description=(
        "Read-only lark-cli query/search across Feishu IM, docs, wiki, "
        "calendar, tasks, and mail. Rejects any mutating or destructive call."
    ),
    parameters={
        "type": "object",
        "properties": {
            "args": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "minItems": 1,
            },
            "identity": {
                "type": "string",
                "enum": ["user", "bot", "auto"],
            },
        },
        "required": ["args"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.PARALLEL,
    effect=ToolEffect.READ_ONLY,
)

LARK_FULL_SPEC = ToolSpec(
    name="lark_full",
    description=(
        "Full lark-cli business suite for doc_research (docs, comments, wiki, "
        "base, sheets, slides, calendar, tasks, mail, minutes). High-risk "
        "writes require approved=true after user need_decision; doc writes "
        "verify via verify_args + expected_text read-back."
    ),
    parameters={
        "type": "object",
        "properties": {
            "args": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "minItems": 1,
            },
            "identity": {
                "type": "string",
                "enum": ["user", "bot", "auto"],
            },
            "approved": {"type": "boolean"},
            "verify_args": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
            },
            "expected_text": {"type": "string"},
        },
        "required": ["args"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    resources=("lark_write_lock",),
    effect=ToolEffect.NON_IDEMPOTENT,
)


def _refine_lark_full(spec: ToolSpec, args: Mapping[str, Any]) -> ToolSpec:
    raw = args.get("args")
    if isinstance(raw, list) and _is_read_only_command([str(x) for x in raw]):
        return ToolSpec(
            name=spec.name,
            description=spec.description,
            parameters=spec.parameters,
            mode=ToolExecutionMode.PARALLEL,
            resources=(),
            effect=ToolEffect.READ_ONLY,
        )
    return spec


async def _run_read_back_check(
    runner: LarkCliRunner,
    verify_args: Sequence[str],
    expected_text: str,
    identity: str,
) -> str | None:
    cmd = list(verify_args)
    if "--as" not in cmd:
        cmd.extend(["--as", identity])
    res = await runner(cmd)
    ok, parsed = _parse_lark_response(res)
    if not ok:
        return f"Read-back verification failed: {json.dumps(parsed, ensure_ascii=False)}"
    rendered = json.dumps(parsed, ensure_ascii=False)
    if expected_text and expected_text not in rendered:
        return (
            "Read-back verification mismatch: expected text not found in "
            "persisted Feishu resource."
        )
    return None


def register_lark_cli_tools(
    runtime: NikaToolRuntime,
    *,
    runner: LarkCliRunner = _default_lark_cli_runner,
) -> None:
    """Register lark_read (read-only) and lark_full (guarded suite) tools."""

    async def handle_lark_read(
        args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        del ctx
        cmd = _build_cli_args(args, default_identity="user")
        if not _is_read_only_command(cmd):
            return Completed(
                "lark_read rejects mutating or non-read command; "
                "use doc_research / lark_full.",
                is_error=True,
            )
        res = await runner(cmd)
        ok, parsed = _parse_lark_response(res)
        auth_err = _format_auth_failure(parsed)
        if auth_err is not None:
            return Completed(auth_err, is_error=True)
        return Completed(
            json.dumps(parsed, ensure_ascii=False)[:16_000], is_error=not ok
        )

    async def handle_lark_full(
        args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        del ctx
        cmd = _build_cli_args(args, default_identity="user")
        approved = bool(args.get("approved", False))
        if _is_high_risk_command(cmd) and not approved:
            return Completed(
                "[NEED_DECISION] High-risk Feishu write blocked "
                f"(command: {' '.join(cmd[:4])}). Request user approval via "
                "report_task(status='need_decision') before retrying with "
                "approved=true.",
                is_error=True,
            )
        res = await runner(cmd)
        ok, parsed = _parse_lark_response(res)
        auth_err = _format_auth_failure(parsed)
        if auth_err is not None:
            return Completed(auth_err, is_error=True)
        if not ok:
            return Completed(
                json.dumps(parsed, ensure_ascii=False)[:16_000], is_error=True
            )
        verify_raw = args.get("verify_args")
        expected = str(args.get("expected_text", "")).strip()
        if isinstance(verify_raw, list) and verify_raw:
            identity = str(args.get("identity") or "user").strip().lower()
            err = await _run_read_back_check(
                runner, [str(x) for x in verify_raw], expected, identity
            )
            if err is not None:
                return Completed(err, is_error=True)
        return Completed(json.dumps(parsed, ensure_ascii=False)[:16_000])

    runtime.register(LARK_READ_SPEC, handle_lark_read)
    runtime.register(
        LARK_FULL_SPEC, handle_lark_full, refiner=_refine_lark_full
    )
