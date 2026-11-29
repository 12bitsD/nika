"""Validate host bash against caller-supplied workspace path resolvers."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from .parser import _split_bash_commands, _tokenize_bash
from .rules import _bash_commands_error, _bash_redirect_error, _BashGuard


def validate_host_bash(
    command: str,
    *,
    cwd: Path,
    resolve_read_target: Callable[[str], Path],
    resolve_write_target: Callable[[str], Path],
) -> str | None:
    tokens, error = _tokenize_bash(command)
    if error is not None:
        return error
    guard = _BashGuard(cwd, resolve_read_target, resolve_write_target)
    commands, error = _split_bash_commands(
        tokens,
        lambda operator, target: _bash_redirect_error(
            operator, target, guard
        ),
    )
    if error is not None:
        return error
    return _bash_commands_error(commands, guard)
