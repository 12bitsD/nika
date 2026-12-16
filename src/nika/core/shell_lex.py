"""Shared POSIX shell lexing helpers for command guards (no shell execution)."""

from __future__ import annotations

import shlex
from collections.abc import Iterator, Sequence

GIT_VALUE_FLAGS = frozenset(
    {
        "-C",
        "-c",
        "--git-dir",
        "--work-tree",
        "--namespace",
        "--super-prefix",
        "--config-env",
    }
)

_ENV_VALUE_FLAGS = frozenset(
    {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}
)
_SUDO_VALUE_FLAGS = frozenset(
    {
        "-u",
        "--user",
        "-g",
        "--group",
        "-p",
        "--prompt",
        "-C",
        "--close-from",
        "-r",
        "--role",
        "-t",
        "--type",
        "-T",
        "--command-timeout",
        "-h",
        "--host",
    }
)
_WRAPPER_FLAGS: dict[str, frozenset[str]] = {
    "env": _ENV_VALUE_FLAGS,
    "sudo": _SUDO_VALUE_FLAGS,
    "command": frozenset(),
    "builtin": frozenset(),
    "exec": frozenset(),
    "nohup": frozenset(),
}

_WRITE_REDIRECTS = frozenset({">", ">>", ">|", "&>", "&>>", "<>"})


def command_basename(argv0: str) -> str:
    return argv0.rsplit("/", 1)[-1]


def _is_compact_value_flag(tok: str, value_flags: frozenset[str]) -> bool:
    return any(
        len(flag) == 2 and tok.startswith(flag) and len(tok) > 2
        for flag in value_flags
    )


def strip_global_flags(
    tokens: Sequence[str], value_flags: frozenset[str]
) -> list[str]:
    """Drop global CLI flags (e.g. git -C <dir> -c k=v) and keep operands."""
    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            out.extend(tokens[i + 1 :])
            break
        if tok in value_flags:
            i += 2
            continue
        if tok.startswith("-") and (
            "=" in tok or _is_compact_value_flag(tok, value_flags)
        ):
            i += 1
            continue
        out.append(tok)
        i += 1
    return out


def _drop_options(
    tokens: Sequence[str], value_flags: frozenset[str]
) -> list[str]:
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            return list(tokens[i + 1 :])
        if not tok.startswith("-") or tok == "-":
            break
        i += 2 if tok in value_flags else 1
    return list(tokens[i:])


def _is_assignment(tok: str) -> bool:
    head, sep, _ = tok.partition("=")
    if not sep or not head or "/" in head:
        return False
    valid_start = head[0].isalpha() or head[0] == "_"
    return valid_start and head.replace("_", "a").isalnum()


def strip_command_wrappers(argv: Sequence[str]) -> list[str]:
    """Unwrap leading VAR=val assignments plus env/sudo/command prefixes."""
    tokens = list(argv)
    for _ in range(8):
        while tokens and _is_assignment(tokens[0]):
            tokens = tokens[1:]
        if not tokens:
            return []
        flags = _WRAPPER_FLAGS.get(command_basename(tokens[0]))
        if flags is None:
            break
        tokens = _drop_options(tokens[1:], flags)
    while tokens and _is_assignment(tokens[0]):
        tokens = tokens[1:]
    return tokens


class _QuoteState:
    """Track POSIX single/double quote and backslash escape state."""

    def __init__(self) -> None:
        self.single = False
        self.double = False
        self.escaped = False

    def feed(self, ch: str) -> None:
        if self.escaped:
            self.escaped = False
        elif ch == "\\" and not self.single:
            self.escaped = True
        elif ch == "'" and not self.double:
            self.single = not self.single
        elif ch == '"' and not self.single:
            self.double = not self.double


def _scan_balanced_parens(text: str, start: int) -> tuple[str, int]:
    """Return (inner_body, next_index) for text[start] == '('."""
    depth = 1
    state = _QuoteState()
    i = start + 1
    while i < len(text):
        ch = text[i]
        if not state.escaped and not state.single and ch in ("(", ")"):
            depth += 1 if ch == "(" else -1
            if depth == 0:
                return text[start + 1 : i], i + 1
        state.feed(ch)
        i += 1
    # Unclosed substitution: return the remainder so callers still scan it.
    return text[start + 1 :], len(text)


def _scan_backtick(text: str, start: int) -> tuple[str, int]:
    buf: list[str] = []
    end = start + 1
    n = len(text)
    while end < n:
        ch = text[end]
        if ch == "\\" and end + 1 < n:
            buf.append(text[end + 1])
            end += 2
            continue
        if ch == "`":
            return "".join(buf), end + 1
        buf.append(ch)
        end += 1
    return "".join(buf), n


def _substitution_at(
    command: str, i: int, state: _QuoteState
) -> tuple[str, int] | None:
    if state.single:
        return None
    ch = command[i]
    nxt = command[i + 1] if i + 1 < len(command) else ""
    if ch == "`":
        return _scan_backtick(command, i)
    if ch == "$" and nxt == "(":
        return _scan_balanced_parens(command, i + 1)
    if not state.double and ch in ("<", ">") and nxt == "(":
        return _scan_balanced_parens(command, i + 1)
    return None


def command_substitutions(command: str) -> Iterator[str]:
    """Yield $(...), `...`, <(...) and >(...) bodies outside single quotes."""
    state = _QuoteState()
    i = 0
    while i < len(command):
        sub = None if state.escaped else _substitution_at(command, i, state)
        if sub is not None:
            body, i = sub
            yield body
            continue
        state.feed(command[i])
        i += 1


def iter_shell_segments(command: str, *, _depth: int = 0) -> Iterator[str]:
    """Yield command plus recursively expanded command-substitution bodies."""
    yield command
    if _depth >= 8:
        return
    for sub in command_substitutions(command):
        if sub.strip():
            yield from iter_shell_segments(sub, _depth=_depth + 1)


def _punctuation_tokens(
    segment: str, punctuation_chars: str
) -> list[str] | None:
    try:
        lex = shlex.shlex(
            segment, posix=True, punctuation_chars=punctuation_chars
        )
        lex.whitespace_split = True
        lex.commenters = "#"
        return list(lex)
    except ValueError:
        return None


def split_command_argv(segment: str) -> list[list[str]]:
    """Split a shell segment into argv lists on unquoted ; & | ( ) newlines."""
    tokens = _punctuation_tokens(segment, ";&|()\n")
    if tokens is None:
        return []
    commands: list[list[str]] = []
    cur: list[str] = []
    for tok in tokens:
        if tok and all(c in ";&|()\n" for c in tok):
            if cur:
                commands.append(cur)
                cur = []
        else:
            cur.append(tok)
    if cur:
        commands.append(cur)
    return commands


def iter_write_redirections(segment: str) -> Iterator[str]:
    """Yield target operands of unquoted output redirections (> >> &> ...)."""
    tokens = _punctuation_tokens(segment, ";&|<>()\n")
    if tokens is None:
        return
    expect_target = False
    for tok in tokens:
        if expect_target:
            expect_target = False
            if not any(c in ";&|<>()\n" for c in tok):
                yield tok
            continue
        if tok in _WRITE_REDIRECTS:
            expect_target = True
