"""Path, redirection, environment, and command rules for host bash."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from .parser import _bash_executable_args, _git_global_args, _parse_options
from .policy import (
    _BASH_ALLOWED_EXECUTABLES,
    _BASH_GIT_READ_ONLY,
    _BASH_GIT_SAFE_CONFIG_KEYS,
    _BASH_SAFE_ENV_KEYS,
    _BASH_SECRET_FILENAMES,
    _BASH_URL_SCHEME_RE,
    _BASH_WRITE_ALL_OPERANDS,
    _BASH_WRITE_LAST_OPERAND,
    _BASH_WRITE_REDIRECTS,
    _COMMAND_OPTIONS,
    _GIT_REFLOG_SAFE_ACTIONS,
    _GIT_REFLOG_SAFE_OPTIONS,
    _GIT_SUBCOMMAND_OPTIONS,
    PROTECTED_ANYWHERE,
    PROTECTED_LOWER,
)

_ReadTargetResolver = Callable[[str], Path]
_WriteTargetResolver = Callable[[str], Path]


def _bash_secret_filename(filename: str) -> bool:
    if filename in _BASH_SECRET_FILENAMES or filename == "secrets.env":
        return True
    if filename.startswith(".env."):
        return True
    return filename.endswith((".key", ".p12", ".pem", ".pfx", ".ppk"))


def _bash_secret_path(parts: Sequence[str]) -> bool:
    if ".ssh" in parts:
        return True
    if ".aws" in parts and parts[-1] == "credentials":
        return True
    return _bash_secret_filename(parts[-1])


def _bash_lexical_path_error(raw_path: str) -> str | None:
    normalized = raw_path.replace("\\", "/").lower()
    parts = [part for part in normalized.split("/") if part]
    protected = any(
        part in PROTECTED_LOWER or part in PROTECTED_ANYWHERE
        for part in parts
    )
    if protected:
        return f"Protected behavior path denied: {raw_path}"
    if parts and _bash_secret_path(parts):
        return f"Secret file access denied: {raw_path}"
    return None


def _bash_path_candidates(raw: str) -> list[str]:
    candidates = [raw]
    if "=" in raw:
        candidates.append(raw.split("=", 1)[1])
    return candidates


def _bash_looks_like_path(candidate: str, cwd: Path) -> bool:
    if candidate.startswith(("/", "~", "./", "../")):
        return True
    if "/" in candidate or "\\" in candidate:
        return True
    return (cwd / candidate).exists()


def _bash_candidate_error(candidate: str, guard: _BashGuard) -> str | None:
    if not candidate or candidate == "-":
        return None
    error = _bash_lexical_path_error(candidate)
    if error is not None:
        return error
    scheme_match = _BASH_URL_SCHEME_RE.match(candidate)
    if scheme_match is not None:
        scheme = scheme_match.group(1).lower()
        if scheme not in {"http", "https"}:
            return f"Non-http(s) URL scheme denied: {scheme}"
        return None
    if not _bash_looks_like_path(candidate, guard.cwd):
        return None
    try:
        lexical = Path(candidate).expanduser()
        target = lexical if lexical.is_absolute() else guard.cwd / lexical
        resolved = guard.resolve_read_target(str(target))
    except (OSError, RuntimeError, ValueError) as exc:
        return str(exc)
    return _bash_lexical_path_error(str(resolved))


def _bash_argument_error(raw: str, guard: _BashGuard) -> str | None:
    for candidate in _bash_path_candidates(raw):
        error = _bash_candidate_error(candidate, guard)
        if error is not None:
            return error
    return None


@dataclass(frozen=True)
class _BashGuard:
    cwd: Path
    resolve_read_target: _ReadTargetResolver
    resolve_write_target: _WriteTargetResolver


def _bash_write_target_error(raw_target: str, guard: _BashGuard) -> str | None:
    error = _bash_lexical_path_error(raw_target)
    if error is not None:
        return error
    if _BASH_URL_SCHEME_RE.match(raw_target) is not None:
        return "URL schemes are denied as local write targets"
    try:
        lexical = Path(raw_target).expanduser()
        target = lexical if lexical.is_absolute() else guard.cwd / lexical
        guard.resolve_write_target(str(target))
    except (OSError, RuntimeError, ValueError) as exc:
        return str(exc)
    return None


def _bash_write_all_error(
    operands: Sequence[str], guard: _BashGuard
) -> str | None:
    for operand in operands:
        error = _bash_write_target_error(operand, guard)
        if error is not None:
            return error
    return None


def _bash_write_last_error(
    operands: Sequence[str], guard: _BashGuard
) -> str | None:
    if operands:
        return _bash_write_target_error(operands[-1], guard)
    return None


def _bash_cp_error(operands: Sequence[str], guard: _BashGuard) -> str | None:
    if not operands:
        return None
    destination = operands[-1]
    error = _bash_write_target_error(destination, guard)
    if error is not None:
        return error
    lexical = Path(destination).expanduser()
    resolved = (
        lexical if lexical.is_absolute() else guard.cwd / lexical
    ).resolve()
    if not resolved.is_dir():
        if len(operands) > 2:
            return "cp with multiple sources requires a directory destination"
        return None
    for source in operands[:-1]:
        if source in {".", ".."} or source.endswith("/."):
            return "Directory copy source form is not allowlisted"
        child = resolved / Path(source).name
        error = _bash_write_target_error(str(child), guard)
        if error is not None:
            return error
    return None


def _bash_redirect_error(
    operator: str, raw_target: str, guard: _BashGuard
) -> str | None:
    error = _bash_lexical_path_error(raw_target)
    if error is not None:
        return error
    if _BASH_URL_SCHEME_RE.match(raw_target) is not None:
        return "URL schemes are denied as redirection targets"
    try:
        lexical = Path(raw_target).expanduser()
        target = lexical if lexical.is_absolute() else guard.cwd / lexical
        if operator in _BASH_WRITE_REDIRECTS:
            guard.resolve_write_target(str(target))
        else:
            guard.resolve_read_target(str(target))
    except (OSError, RuntimeError, ValueError) as exc:
        return str(exc)
    return None


def _git_executable_option_error(token: str) -> str | None:
    if token == "--exec-path" or token.startswith("--exec-path="):
        return "git --exec-path is denied"
    if token in {"-p", "--paginate"}:
        return "git pagers are denied in host bash"
    if token in {"--ext-diff", "--textconv"}:
        return "External git diff/textconv commands are denied"
    if token == "--output" or token.startswith("--output="):
        return "Git --output file writes are denied in host bash"
    return None


def _git_config_error(args: Sequence[str]) -> str | None:
    index = 1
    while index < len(args):
        token = args[index]
        option_error = _git_executable_option_error(token)
        if option_error is not None:
            return option_error
        config: str | None = None
        if token in {"-c", "--config-env"}:
            if index + 1 >= len(args):
                return f"Missing git config value after {token}"
            config = args[index + 1]
            index += 1
        elif token.startswith("--config-env="):
            config = token.split("=", 1)[1]
        if config is not None:
            key = config.partition("=")[0].lower()
            if key not in _BASH_GIT_SAFE_CONFIG_KEYS:
                return f"Git config key is not allowlisted: {key}"
        index += 1
    return None


def _git_reflog_action(args: Sequence[str]) -> str | None:
    found = False
    for token in args:
        if token == "reflog" and not found:
            found = True
            continue
        if found and not token.startswith("-"):
            return token.lower()
    return None


def _git_reflog_options_error(args: Sequence[str]) -> str | None:
    found = False
    for token in args:
        if token == "reflog" and not found:
            found = True
            continue
        if not found or not token.startswith("-"):
            continue
        option = token.partition("=")[0]
        if option not in _GIT_REFLOG_SAFE_OPTIONS:
            return f"Reflog option is not read-only: {option}"
    return None


def _git_reflog_error(args: Sequence[str]) -> str | None:
    action = _git_reflog_action(args)
    if action is not None and action not in _GIT_REFLOG_SAFE_ACTIONS:
        return "Only `git reflog show`, `exists`, or `list` is allowed"
    return _git_reflog_options_error(args)


def _git_bash_error(args: Sequence[str]) -> str | None:
    error = _git_config_error(args)
    if error is not None:
        return error
    parsed = _git_global_args(args)
    if parsed.error is not None:
        return parsed.error
    if not parsed.operands:
        return None
    subcommand = parsed.operands[0].lower()
    if subcommand == "push":
        return (
            "[NEED_DECISION] Host `git push` must use git_host_push "
            "with explicit owner approval"
        )
    if subcommand not in _BASH_GIT_READ_ONLY:
        return f"Git command may mutate .git and is denied: {subcommand}"
    if subcommand == "reflog":
        return _git_reflog_error(parsed.operands)
    spec = _GIT_SUBCOMMAND_OPTIONS[subcommand]
    return _parse_options(parsed.operands[1:], spec, start=0).error


def _bash_env_assignment_error(token: str) -> str | None:
    key = token.split("=", 1)[0]
    if key not in _BASH_SAFE_ENV_KEYS:
        return f"Environment assignment is not allowlisted: {key}"
    return None


def _bash_leading_assignments_error(args: Sequence[str]) -> str | None:
    for token in args:
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", token):
            return None
        error = _bash_env_assignment_error(token)
        if error is not None:
            return error
    return None


def _python_command(
    args: Sequence[str],
) -> tuple[str, Sequence[str], str | None]:
    executable = Path(args[0]).name.lower()
    if not executable.startswith("python"):
        return executable, args, None
    if len(args) < 3 or args[1] != "-m" or args[2] != "pytest":
        return (
            executable,
            args,
            "Python is restricted to `python -m pytest` in host bash",
        )
    return "pytest", ("pytest", *args[3:]), None


def _bash_parsed_command_error(
    executable: str, args: Sequence[str], guard: _BashGuard
) -> str | None:
    parsed = _parse_options(args, _COMMAND_OPTIONS[executable])
    if parsed.error is not None:
        return parsed.error
    if executable in _BASH_WRITE_ALL_OPERANDS:
        return _bash_write_all_error(parsed.operands, guard)
    if executable == "cp":
        return _bash_cp_error(parsed.operands, guard)
    if executable in _BASH_WRITE_LAST_OPERAND:
        return _bash_write_last_error(parsed.operands, guard)
    return None


def _bash_simple_command_error(
    args: Sequence[str], guard: _BashGuard
) -> str | None:
    if not args:
        return None
    executable, command_args, error = _python_command(args)
    if error is not None:
        return error
    if executable not in _BASH_ALLOWED_EXECUTABLES:
        return (
            f"Executable is not allowlisted for host bash: {args[0]}; "
            "use sandbox_bash or dedicated read/write/edit/grep tools"
        )
    if executable == "git":
        return _git_bash_error(command_args)
    return _bash_parsed_command_error(executable, command_args, guard)


def _bash_commands_error(
    commands: Sequence[Sequence[str]], guard: _BashGuard
) -> str | None:
    for argv in commands:
        error = _bash_leading_assignments_error(argv)
        if error is not None:
            return error
        executable_args = _bash_executable_args(argv)
        error = _bash_simple_command_error(executable_args, guard)
        if error is not None:
            return error
        if executable_args:
            error = _bash_lexical_path_error(executable_args[0])
            if error is not None:
                return error
        for argument in executable_args[1:]:
            error = _bash_argument_error(argument, guard)
            if error is not None:
                return error
    return None
