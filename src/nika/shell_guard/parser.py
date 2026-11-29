"""Shell token, option, glob, and redirection parsing."""

from __future__ import annotations

import re
import shlex
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from .policy import (
    _BASH_FD_REDIRECTS,
    _BASH_QUOTED_OR_ESCAPED_RE,
    _BASH_READ_REDIRECTS,
    _BASH_RESERVED_WORDS,
    _BASH_SEPARATORS,
    _BASH_WRITE_REDIRECTS,
    _GIT_GLOBAL_OPTIONS,
    _OptionSpec,
)

_RedirectValidator = Callable[[str, str], str | None]


@dataclass(frozen=True)
class _ParsedOptions:
    operands: tuple[str, ...]
    error: str | None = None


def _option_value_error(value: str) -> str | None:
    if not value:
        return "Option values must be non-empty"
    return None


def _next_separate_value(
    args: Sequence[str], index: int
) -> tuple[int, str | None]:
    if index + 1 >= len(args):
        return index, f"Missing value after {args[index]}"
    error = _option_value_error(args[index + 1])
    if error is not None:
        return index, error
    return index + 2, None


def _next_long_value(
    token: str, spec: _OptionSpec, index: int
) -> tuple[int, str | None]:
    name, separator, value = token.partition("=")
    if not separator or name not in spec.values | spec.optional_values:
        return index, f"Unknown option: {token}"
    error = _option_value_error(value)
    if error is not None:
        return index, error
    return index + 1, None


def _parse_options(
    args: Sequence[str], spec: _OptionSpec, *, start: int = 1
) -> _ParsedOptions:
    operands: list[str] = []
    index = start
    while index < len(args):
        token = args[index]
        if token == "--":
            operands.extend(args[index + 1 :])
            return _ParsedOptions(tuple(operands))
        if token in spec.boolean:
            index += 1
            continue
        if token in spec.optional_values:
            index += 1
            continue
        if token in spec.values:
            next_index, error = _next_separate_value(args, index)
            if error is not None:
                return _ParsedOptions((), error)
            index = next_index
            continue
        if token.startswith("--"):
            next_index, error = _next_long_value(token, spec, index)
            if error is not None:
                return _ParsedOptions((), error)
            index = next_index
            continue
        if token.startswith("-"):
            return _ParsedOptions((), f"Unknown or attached option: {token}")
        operands.append(token)
        index += 1
    return _ParsedOptions(tuple(operands))


def _git_global_args(args: Sequence[str]) -> _ParsedOptions:
    index = 1
    while index < len(args):
        token = args[index]
        if token in _GIT_GLOBAL_OPTIONS.boolean:
            index += 1
            continue
        if token in _GIT_GLOBAL_OPTIONS.values:
            if index + 1 >= len(args):
                return _ParsedOptions((), f"Missing value after {token}")
            index += 2
            continue
        if token.startswith("--"):
            name, separator, _ = token.partition("=")
            if separator and name in _GIT_GLOBAL_OPTIONS.values:
                index += 1
                continue
            return _ParsedOptions((), f"Unknown git global option: {token}")
        if token.startswith("-"):
            return _ParsedOptions((), f"Unknown or attached git option: {token}")
        return _ParsedOptions(tuple(args[index:]))
    return _ParsedOptions(())


@dataclass(frozen=True)
class _BashRedirectResult:
    next_index: int
    error: str | None = None


def _bash_redirect_at(
    tokens: Sequence[str],
    index: int,
    validate_redirect: _RedirectValidator,
) -> _BashRedirectResult:
    token = tokens[index]
    redirects = (
        _BASH_WRITE_REDIRECTS | _BASH_READ_REDIRECTS | _BASH_FD_REDIRECTS
    )
    if token not in redirects and token not in {"<<", "<<<"}:
        return _BashRedirectResult(index)
    if token in {"<<", "<<<"}:
        return _BashRedirectResult(
            index + 1, "Here-documents and here-strings are denied"
        )
    if index + 1 >= len(tokens):
        return _BashRedirectResult(
            index + 1, f"Missing redirection target after {token}"
        )
    target = tokens[index + 1]
    if token in _BASH_FD_REDIRECTS and target in {"0", "1", "2", "-"}:
        return _BashRedirectResult(index + 2)
    operator = {">&": ">", "<&": "<"}.get(token, token)
    error = validate_redirect(operator, target)
    return _BashRedirectResult(index + 2, error)


def _split_bash_commands(
    tokens: Sequence[str],
    validate_redirect: _RedirectValidator,
) -> tuple[list[list[str]], str | None]:
    commands: list[list[str]] = []
    current: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in _BASH_SEPARATORS:
            if current:
                commands.append(current)
                current = []
            index += 1
            continue
        redirect = _bash_redirect_at(tokens, index, validate_redirect)
        if redirect.error is not None:
            return [], redirect.error
        if redirect.next_index != index:
            index = redirect.next_index
            continue
        current.append(token)
        index += 1
    if current:
        commands.append(current)
    return commands, None


def _bash_token_error(token: str) -> str | None:
    if "{" in token or "}" in token:
        return (
            "Brace expansion and shell groups are denied; "
            "use sandbox_bash or dedicated tools"
        )
    if token in {"(", ")"} or token in _BASH_RESERVED_WORDS:
        return f"Unsupported shell control syntax: {token}"
    if "$" in token and token != "$!":
        return "Shell expansion and command substitution are denied"
    return None


def _bash_tokens_error(tokens: Sequence[str]) -> str | None:
    for token in tokens:
        error = _bash_token_error(token)
        if error is not None:
            return error
    return None


def _bash_executable_args(argv: Sequence[str]) -> Sequence[str]:
    start = 0
    while start < len(argv) and re.match(
        r"^[A-Za-z_][A-Za-z0-9_]*=", argv[start]
    ):
        start += 1
    return argv[start:]


def _has_unquoted_glob(command: str) -> bool:
    unquoted = _BASH_QUOTED_OR_ESCAPED_RE.sub("", command)
    return any(char in unquoted for char in ("*", "?", "[", "]"))


def _tokenize_bash(command: str) -> tuple[list[str], str | None]:
    if any(char in command for char in ("\x00", "\n", "\r", "`")):
        return [], "Multiline commands, NUL bytes, and backticks are denied"
    if _has_unquoted_glob(command):
        return [], "Unquoted shell globbing is denied in host bash"
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.commenters = ""
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError as exc:
        return [], f"Invalid shell syntax: {exc}"
    return tokens, _bash_tokens_error(tokens)
