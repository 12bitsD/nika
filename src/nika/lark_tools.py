"""lark-cli dual-identity tool wrapper with allowlists, auth check & read-back.

Spec / Ownership:
- Wraps local `lark-cli` (Bot + User identities) with structured JSON parsing
  matching Spike B (`{"ok": true|false, ...}` and exit code 3 auth expiry).
- Enforces strict permission split: `lark_read` (read-only for main) vs
  `lark_full` (full suite for doc_research) with high-risk write interception
  (delete / overwrite / permission) and mandatory post-write read-back check.
"""

from __future__ import annotations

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

from .contracts import ApprovalScope
from .proc import run_bounded_process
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

_RAW_API_VALUE_OPTIONS = frozenset(
    {"--as", "--format", "--jq", "-q", "--page-size", "--page-token"}
)
_RAW_API_BOOLEAN_OPTIONS = frozenset({"--json", "-v", "--verbose"})
_LARK_CLI_MAX_OUTPUT_BYTES = 8 * 1024 * 1024
_LARK_RESULT_RENDER_CAP = 16_000
_LARK_ERROR_RAW_CAP = 2000


@dataclass(frozen=True)
class CliResult:
    """Normalized subprocess result from invoking lark-cli."""

    returncode: int
    stdout: str
    stderr: str


LarkCliRunner = Callable[[Sequence[str]], Awaitable[CliResult]]


async def _default_lark_cli_runner(
    args: Sequence[str], stdin_bytes: bytes | None = None
) -> CliResult:
    env = dict(os.environ)
    env["LARK_CLI_NO_PROXY_WARN"] = "1"
    result = await run_bounded_process(
        ["lark-cli", *args],
        env=env,
        stdin_bytes=stdin_bytes,
        max_seconds=30.0,
        max_output_bytes=_LARK_CLI_MAX_OUTPUT_BYTES,
    )
    if result.timed_out:
        raise TimeoutError
    return CliResult(
        returncode=int(result.returncode or 0),
        stdout=result.stdout.strip(),
        stderr=result.stderr.strip(),
    )


def _command_position_args(args: Sequence[str]) -> list[str]:
    low = [a.lower().strip() for a in args if a.strip()]
    value_options = {"--as", "--topic", "--format"}
    positioned: list[str] = []
    index = 0
    while index < len(low):
        token = low[index]
        if token == "--":
            positioned.extend(low[index + 1 :])
            break
        if token.startswith("-"):
            if token in value_options and "=" not in token:
                index += 2
            else:
                index += 1
            continue
        positioned.append(token)
        index += 1
    return positioned


def _is_read_only_verb(token: str) -> bool:
    if token in READ_ONLY_VERBS:
        return True
    return token.split("_", 1)[0] in {
        "get",
        "list",
        "search",
        "read",
        "info",
        "meta",
        "status",
        "retrieve",
    }


def _read_only_option_prefix_is_safe(args: Sequence[str]) -> bool:
    known_value_options = {"--as", "--topic", "--format"}
    known_boolean_options = {"--json", "-v", "--verbose"}
    low = [a.lower().strip() for a in args if a.strip()]
    options = True
    index = 0
    while index < len(low):
        token = low[index]
        if options and token == "--":
            options = False
        elif options and token.startswith("-"):
            option_name = token.split("=", 1)[0]
            if option_name in known_boolean_options:
                index += 1
                continue
            if option_name not in known_value_options:
                return False
            if "=" not in token:
                index += 1
        elif _is_read_only_verb(token):
            return True
        index += 1
    return True


def _consume_raw_api_option(args: Sequence[str], index: int) -> int | None:
    token = args[index].strip().lower()
    name, separator, inline_value = token.partition("=")
    if name in _RAW_API_BOOLEAN_OPTIONS:
        return None if separator else index + 1
    if name not in _RAW_API_VALUE_OPTIONS:
        return None
    if separator:
        return index + 1 if inline_value else None
    if index + 1 >= len(args):
        return None
    value = args[index + 1].strip()
    if not value or value.startswith("-"):
        return None
    return index + 2


def _is_safe_raw_api_get(args: Sequence[str]) -> bool:
    positioned: list[str] = []
    options = True
    index = 0
    while index < len(args):
        token = args[index].strip().lower()
        if not token:
            index += 1
            continue
        if options and token == "--":
            options = False
            index += 1
            continue
        if not options or not token.startswith("-"):
            positioned.append(token)
            index += 1
            continue
        next_index = _consume_raw_api_option(args, index)
        if next_index is None:
            return False
        index = next_index
    return (
        len(positioned) == 3
        and positioned[:2] == ["api", "get"]
        and not positioned[2].startswith("-")
    )


def _is_read_only_command(args: Sequence[str]) -> bool:
    positioned = _command_position_args(args)
    if not positioned or _is_high_risk_command(args):
        return False
    if positioned[0] == "api":
        return _is_safe_raw_api_get(args)
    if not _read_only_option_prefix_is_safe(args):
        return False
    return any(_is_read_only_verb(token) for token in positioned[:2])


def _is_high_risk_command(args: Sequence[str]) -> bool:
    positioned = _command_position_args(args)
    if positioned and positioned[0] == "api":
        if not _is_safe_raw_api_get(args):
            return True
    tokens: set[str] = set()
    for arg in args:
        normalized = (
            arg.lower().strip().lstrip("+").replace("-", "_").replace(".", "_")
        )
        tokens.add(normalized)
        tokens.update(part for part in normalized.split("_") if part)
    return bool(tokens & HIGH_RISK_TOKENS)


def _is_safe_read_only_command(args: Sequence[str]) -> bool:
    return _is_read_only_command(args) and not _is_high_risk_command(args)


def _is_document_mutation_command(args: Sequence[str]) -> bool:
    positioned = _command_position_args(args)
    if not positioned or _is_safe_read_only_command(args):
        return False
    if positioned[0] in {"doc", "docs", "docx"}:
        return True
    return positioned[0] == "api" and any(
        "docx" in token or "document" in token for token in positioned[2:]
    )


def _document_verification_missing(
    cmd: Sequence[str], verify_cmd: Sequence[str] | None, expected: str
) -> bool:
    if not _is_document_mutation_command(cmd):
        return False
    return verify_cmd is None or not expected


def _parse_lark_response(res: CliResult) -> tuple[bool, dict[str, Any]]:
    raw = res.stdout or res.stderr
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return False, {
                "raw": raw[:_LARK_ERROR_RAW_CAP],
                "returncode": res.returncode,
                "parse_error": "Expected JSON object",
            }
        ok = res.returncode == 0 and parsed.get("ok") is not False
        return ok, parsed
    except ValueError as exc:
        return False, {
            "raw": raw[:_LARK_ERROR_RAW_CAP],
            "returncode": res.returncode,
            "parse_error": str(exc),
        }
    return res.returncode == 0, {
        "raw": raw[:_LARK_ERROR_RAW_CAP],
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
    return f"[LARK_AUTH_REQUIRED:{subtype}] {msg}\nRenewal action: {hint}"


def _has_identity_arg(cmd: Sequence[str]) -> bool:
    return any(token == "--as" or token.startswith("--as=") for token in cmd)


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
    if not _has_identity_arg(cmd):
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
        "writes require a server-side owner approval grant issued after "
        "need_decision confirmation; doc writes verify via verify_args + "
        "expected_text read-back."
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
    if not isinstance(raw, list) or not _is_safe_read_only_command(
        [str(x) for x in raw]
    ):
        return spec
    verify_raw = args.get("verify_args")
    if isinstance(verify_raw, list) and verify_raw:
        if not _is_safe_read_only_command([str(x) for x in verify_raw]):
            return spec
    elif verify_raw is not None and not isinstance(verify_raw, list):
        return spec
    return ToolSpec(
        name=spec.name,
        description=spec.description,
        parameters=spec.parameters,
        mode=ToolExecutionMode.PARALLEL,
        resources=(),
        effect=ToolEffect.READ_ONLY,
    )


def _effective_identity(cmd: Sequence[str], fallback: str) -> str:
    identity = fallback
    for index, token in enumerate(cmd):
        if token == "--as" and index + 1 < len(cmd):
            identity = cmd[index + 1].strip().lower()
        elif token.startswith("--as="):
            identity = token.partition("=")[2].strip().lower()
    return identity


async def _run_read_back_check(
    runner: LarkCliRunner,
    verify_args: Sequence[str],
    expected_text: str,
    identity: str,
) -> str | None:
    cmd = list(verify_args)
    if not _has_identity_arg(cmd):
        cmd.extend(["--as", identity])
    try:
        res = await runner(cmd)
    except (OSError, RuntimeError, TimeoutError) as exc:
        return f"Read-back verification failed: {exc}"
    ok, parsed = _parse_lark_response(res)
    if not ok:
        rendered = json.dumps(parsed, ensure_ascii=False)
        return f"Read-back verification failed: {rendered}"
    rendered = json.dumps(parsed, ensure_ascii=False)
    if expected_text and expected_text not in rendered:
        return (
            "Read-back verification mismatch: expected text not found in "
            "persisted Feishu resource."
        )
    return None


def _lark_verification_failure(cmd: Sequence[str], err: str) -> Completed:
    if _is_safe_read_only_command(cmd):
        return Completed(err, is_error=True)
    return Completed(
        f"[UNCERTAIN] Write may have persisted; {err}. "
        "Query current state before retrying.",
        is_error=True,
    )


def _validated_verify_args(args: Mapping[str, Any]) -> list[str] | None:
    raw = args.get("verify_args")
    if not isinstance(raw, list) or not raw:
        return None
    cmd = [str(x).strip() for x in raw]
    if not _is_safe_read_only_command(cmd):
        raise ValueError(
            "verify_args must contain only a read-only lark-cli command "
            "without high-risk operations."
        )
    return cmd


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
        if not _is_safe_read_only_command(cmd):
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
            json.dumps(parsed, ensure_ascii=False)[:_LARK_RESULT_RENDER_CAP],
            is_error=not ok,
        )

    async def handle_lark_full(
        args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        cmd = _build_cli_args(args, default_identity="user")
        verify_cmd = _validated_verify_args(args)
        expected = str(args.get("expected_text", "")).strip()
        if _document_verification_missing(cmd, verify_cmd, expected):
            return Completed(
                "Feishu document mutations require non-empty verify_args and "
                "expected_text for mandatory read-back verification.",
                is_error=True,
            )
        if _is_high_risk_command(cmd) and not runtime.consume_approval(
            ctx.session_id, ApprovalScope.LARK_HIGH_RISK
        ):
            return Completed(
                "[NEED_DECISION] High-risk Feishu write blocked "
                f"(command: {' '.join(cmd[:4])}). Request user approval via "
                "report_task(status='need_decision') before retrying.",
                is_error=True,
            )
        res = await runner(cmd)
        ok, parsed = _parse_lark_response(res)
        auth_err = _format_auth_failure(parsed)
        if auth_err is not None:
            return Completed(auth_err, is_error=True)
        if not ok:
            return Completed(
                json.dumps(parsed, ensure_ascii=False)[
                    :_LARK_RESULT_RENDER_CAP
                ],
                is_error=True,
            )
        if verify_cmd:
            fallback = str(args.get("identity") or "user").strip().lower()
            identity = _effective_identity(cmd, fallback)
            err = await _run_read_back_check(
                runner, verify_cmd, expected, identity
            )
            if err is not None:
                return _lark_verification_failure(cmd, err)
        return Completed(
            json.dumps(parsed, ensure_ascii=False)[:_LARK_RESULT_RENDER_CAP]
        )

    runtime.register(LARK_READ_SPEC, handle_lark_read)
    runtime.register(
        LARK_FULL_SPEC, handle_lark_full, refiner=_refine_lark_full
    )
