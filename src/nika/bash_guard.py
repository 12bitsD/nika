"""Hard approval gate for catastrophic bash commands (rm -rf /, force push...)."""

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .contracts import ApprovalScope
from .tools import NikaToolRuntime
from .watch_guard import _strip_global_flags

_SHELL_NAMES = frozenset({"sh", "bash", "dash", "zsh"})
_POWER_CMDS = frozenset({"shutdown", "reboot", "halt", "poweroff"})
_WRAPPERS = frozenset({"sudo", "command", "nohup"})
_RM_ROOT_TARGETS = frozenset({"/", "/*", "~", "$HOME", "${HOME}", ".."})
_GIT_VALUE_FLAGS = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix"}
)
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SEPARATORS = frozenset(";&|\n")


def _tokenize_segments(command: str) -> list[list[str]]:
    """Split a shell string into argv segments on unquoted ;, &&, ||, |."""
    lex = shlex.shlex(command, posix=True, punctuation_chars=";&|\n")
    lex.whitespace_split = True
    lex.commenters = ""
    segments: list[list[str]] = []
    current: list[str] = []
    for tok in lex:
        if tok and all(ch in _SEPARATORS for ch in tok):
            if current:
                segments.append(current)
                current = []
        else:
            current.append(tok)
    if current:
        segments.append(current)
    return segments


def _strip_wrappers(argv: list[str]) -> list[str]:
    rest = list(argv)
    while rest:
        head = rest[0].rsplit("/", 1)[-1]
        if _ASSIGNMENT_RE.match(rest[0]) or head in _WRAPPERS:
            rest.pop(0)
            continue
        if head == "env":
            rest.pop(0)
            while rest and (
                rest[0].startswith("-") or _ASSIGNMENT_RE.match(rest[0])
            ):
                rest.pop(0)
            continue
        break
    return rest


def _rm_reason(rest: list[str]) -> str:
    flags = "".join(a[1:] for a in rest if a.startswith("-") and a != "--")
    recursive = bool(set(flags) & {"r", "R"}) or "--recursive" in rest
    forced = "f" in flags or "--force" in rest
    if not (recursive and forced):
        return ""
    targets = [a for a in rest if not a.startswith("-")]
    if "--" in rest:
        idx = rest.index("--")
        targets = rest[idx + 1 :]
    for arg in targets:
        if arg in _RM_ROOT_TARGETS or arg.rstrip("/") in ("~", ".."):
            return f"rm -rf targets critical path '{arg}'"
    return ""


def _git_clean_reason(flags: list[str]) -> str:
    joined = "".join(f[1:] for f in flags)
    aggressive = bool(set(joined) & {"x", "X"}) or joined.count("f") >= 2
    if "d" in joined and aggressive:
        return "git clean with -d and -x/-ff deletes untracked directories"
    return ""


def _is_force_push_flag(arg: str) -> bool:
    if arg.startswith("--"):
        return arg.split("=", 1)[0] in ("--force", "--force-with-lease")
    return arg.startswith("-") and "f" in arg[1:]


def _git_push_or_reset(sub: str, flags: list[str]) -> str:
    if sub == "push" and any(_is_force_push_flag(a) for a in flags):
        return "git push --force rewrites remote history"
    if sub == "reset" and "--hard" in flags:
        return "git reset --hard discards uncommitted changes"
    return _git_clean_reason(flags) if sub == "clean" else ""


def _git_reason(rest: list[str]) -> str:
    cleaned = _strip_global_flags(rest, _GIT_VALUE_FLAGS)
    sub_idx = next(
        (i for i, a in enumerate(cleaned) if not a.startswith("-")), None
    )
    if sub_idx is None:
        return ""
    flags = [a for a in cleaned[sub_idx + 1 :] if a.startswith("-")]
    return _git_push_or_reset(cleaned[sub_idx], flags)


def _other_reason(name: str, rest: list[str]) -> str:
    if name == "dd" and any(a.startswith("of=/dev/") for a in rest):
        return "dd writes directly to a block device"
    if name in _POWER_CMDS:
        return f"{name} shuts down or reboots the host"
    if name == "mkfs" or name.startswith("mkfs."):
        return f"{name} formats a filesystem"
    return ""


def _shell_inner(argv: list[str]) -> str:
    for idx, arg in enumerate(argv[1:], start=1):
        if arg.startswith("-") and "c" in arg[1:]:
            return argv[idx + 1] if idx + 1 < len(argv) else ""
    return ""


def _segment_reason(argv: list[str], depth: int) -> str:
    cleaned = _strip_wrappers(argv)
    if not cleaned:
        return ""
    name = cleaned[0].rsplit("/", 1)[-1]
    rest = cleaned[1:]
    if name in _SHELL_NAMES and depth < 3:
        inner = _shell_inner(cleaned)
        return dangerous_bash_reason(inner, _depth=depth + 1) if inner else ""
    if name == "rm":
        return _rm_reason(rest)
    if name == "git":
        return _git_reason(rest)
    return _other_reason(name, rest)


def dangerous_bash_reason(command: str, *, _depth: int = 0) -> str:
    """Return a human-readable reason when command is catastrophic, else ''."""
    try:
        segments = _tokenize_segments(command)
    except ValueError:
        return ""
    for argv in segments:
        reason = _segment_reason(argv, _depth)
        if reason:
            return reason
    return ""


def protected_specialists_reason(
    command: str, specialist_dirs: Sequence[Path] = ()
) -> str:
    """Return a reason when command references a protected specialists/ dir."""
    home_tokens = (
        "~/.nika/specialists",
        "$HOME/.nika/specialists",
        "${HOME}/.nika/specialists",
    )
    if any(tok in command for tok in home_tokens):
        return "~/.nika/specialists is protected; specialist prompts cannot be modified"
    home = Path.home().expanduser().resolve()
    expanded = command.replace("${HOME}", str(home)).replace("$HOME", str(home))
    expanded = expanded.replace("~/", f"{home}/")
    default_dir = home / ".nika" / "specialists"
    for raw_dir in (default_dir, *specialist_dirs):
        resolved = raw_dir.expanduser().resolve()
        if resolved.name == "specialists" and str(resolved) in expanded:
            return (
                f"Protected specialist directory '{resolved}' cannot be "
                "modified via bash"
            )
    return ""


def register_bash_guard(
    runtime: NikaToolRuntime, *, specialist_dirs: Sequence[Path] = ()
) -> None:
    """Install dangerous-bash approval gate and specialists/ write guard."""
    if getattr(runtime, "_bash_guard_registered", False):
        return
    runtime._bash_guard_registered = True
    protected_dirs = tuple(specialist_dirs)

    async def _guard(
        tool_name: str,
        arguments: Mapping[str, Any],
        session_id: str,
        specialist: str,
    ) -> tuple[bool, str]:
        del specialist
        if tool_name != "bash":
            return True, ""
        command = str(arguments.get("command") or "")
        protected = protected_specialists_reason(command, protected_dirs)
        if protected:
            return False, protected
        reason = dangerous_bash_reason(command)
        if not reason:
            return True, ""
        if runtime.consume_approval(session_id, ApprovalScope.DANGEROUS_BASH):
            return True, ""
        return False, (
            f"[NEED_DECISION] Dangerous bash blocked ({reason}). "
            "Call report_task(status='need_decision') to ask user for "
            "one-time approval."
        )

    runtime.add_guard_hook(_guard)
