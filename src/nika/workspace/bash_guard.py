"""Hard approval gate for catastrophic bash commands (rm -rf /, force push...)."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from nika.contracts import ApprovalScope
from nika.core.shell_lex import (
    GIT_VALUE_FLAGS,
    command_basename,
    command_substitutions,
    iter_shell_segments,
    iter_write_redirections,
    split_command_argv,
    strip_command_wrappers,
    strip_global_flags,
)
from nika.core.tools import NikaToolRuntime

_SHELL_NAMES = frozenset({"sh", "bash", "dash", "zsh"})
_POWER_CMDS = frozenset({"shutdown", "reboot", "halt", "poweroff"})
_RM_ROOT_TARGETS = frozenset({"/", "/*", "~", "$HOME", "${HOME}", ".."})
_UNPARSEABLE_DANGER_RE = re.compile(
    r"(?:^|[\s/])(rm|sudo|dd|mkfs(?:\.\w+)?|shutdown|reboot|halt|poweroff|git)\b"
)
_INPLACE_WRITE_CMDS = frozenset(
    {
        "rm",
        "rmdir",
        "mkdir",
        "chmod",
        "chown",
        "chgrp",
        "touch",
        "truncate",
        "shred",
        "mkfifo",
        "mknod",
        "tee",
    }
)
_GIT_WRITE_SUBCOMMANDS = frozenset(
    {
        "add",
        "am",
        "apply",
        "checkout",
        "cherry-pick",
        "clean",
        "commit",
        "config",
        "init",
        "merge",
        "mv",
        "pull",
        "push",
        "rebase",
        "reset",
        "restore",
        "rm",
        "stash",
        "switch",
        "tag",
    }
)
_SCRIPT_WRITE_RE = re.compile(
    r"""write_text|write_bytes|unlink|rmtree|os\.remove|os\.rename|shutil\.|"""
    r"""open\([^)]*['"][wa+]"""
)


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
    cleaned = strip_global_flags(rest, GIT_VALUE_FLAGS)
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
    cleaned = strip_command_wrappers(argv)
    if not cleaned:
        return ""
    name = command_basename(cleaned[0])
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
    for segment in iter_shell_segments(command):
        segments = split_command_argv(segment)
        if not segments and segment.strip():
            if _UNPARSEABLE_DANGER_RE.search(segment):
                return (
                    "unparseable shell substitution/quoting containing a "
                    "high-risk command"
                )
            continue
        for argv in segments:
            reason = _segment_reason(argv, _depth)
            if reason:
                return reason
    return ""


def _resolve_shell_path(raw: str, cwd: Path, home: Path) -> Path | None:
    text = raw.strip()
    if not text or any(ch in text for ch in ("*", "?", "[")):
        # Keep glob prefixes like ~/.nika/specialists/* resolvable by stripping
        # the glob suffix rather than skipping the path entirely.
        text = re.split(r"[*?\[]", text, maxsplit=1)[0]
        if not text:
            return None
    if text == "~" or text.startswith("~/"):
        text = str(home) + text[1:]
    text = text.replace("${HOME}", str(home)).replace("$HOME", str(home))
    p = Path(text)
    if not p.is_absolute():
        p = cwd / p
    try:
        return p.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _hits_protected(
    raw: str, cwd: Path, home: Path, roots: Sequence[Path]
) -> Path | None:
    resolved = _resolve_shell_path(raw, cwd, home)
    if resolved is None:
        return None
    for root in roots:
        if resolved == root or root in resolved.parents:
            return root
    return None


def _operands(
    args: Sequence[str], value_flags: frozenset[str] = frozenset()
) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            out.extend(args[i + 1 :])
            break
        if tok in value_flags:
            i += 2
            continue
        if not (tok.startswith("-") and tok != "-"):
            out.append(tok)
        i += 1
    return out


def _flag_values(rest: Sequence[str], names: Sequence[str]) -> list[str]:
    values: list[str] = []
    for i, tok in enumerate(rest[:-1]):
        if tok in names:
            values.append(rest[i + 1])
        else:
            values.extend(
                tok.split("=", 1)[1]
                for name in names
                if tok.startswith(f"{name}=")
            )
    return values


def _copy_or_move_targets(name: str, rest: Sequence[str]) -> list[str]:
    ops = _operands(rest, frozenset({"-t", "--target-directory", "--backup"}))
    targets = _flag_values(rest, ("-t", "--target-directory"))
    if name == "mv":
        targets.extend(ops)
    elif ops:
        targets.append(ops[-1])
    return targets


def _sed_targets(rest: Sequence[str]) -> list[str]:
    inplace = any(a.startswith(("-i", "--in-place")) for a in rest)
    if not inplace:
        return []
    return _operands(rest, frozenset({"-e", "--expression", "-f", "--file"}))


def _git_write_targets(rest: Sequence[str]) -> list[str]:
    cleaned = strip_global_flags(rest, GIT_VALUE_FLAGS)
    sub = next((a for a in cleaned if not a.startswith("-")), "")
    if sub not in _GIT_WRITE_SUBCOMMANDS:
        return []
    targets = _flag_values(rest, ("-C", "--git-dir", "--work-tree"))
    targets.extend(_operands(rest[1:]) if sub == "rm" else [])
    return targets


def _inplace_targets(rest: Sequence[str]) -> list[str]:
    vflags = frozenset(
        {"-t", "--target-directory", "-m", "--mode", "--reference"}
    )
    return _operands(rest, vflags)


def _write_targets(
    name: str, rest: Sequence[str], cwd: Path
) -> tuple[list[str], Path]:
    """Return candidate write-target operands for a write-capable command."""
    if name == "cd" and rest:
        target = next((a for a in rest if not a.startswith("-")), "")
        if target:
            return [], _resolve_shell_path(target, cwd, Path.home()) or cwd
    if name in _INPLACE_WRITE_CMDS:
        return _inplace_targets(rest), cwd
    if name in ("cp", "mv", "ln", "rsync", "install"):
        return _copy_or_move_targets(name, rest), cwd
    if name == "sed":
        return _sed_targets(rest), cwd
    if name == "git":
        return _git_write_targets(rest), cwd
    return [], cwd


def _script_write_hits(
    name: str, cleaned: Sequence[str], roots: Sequence[Path]
) -> Iterator[Path]:
    if name not in ("python", "python3", "node", "perl", "ruby"):
        return
    inner = _shell_inner(list(cleaned))
    if inner and _SCRIPT_WRITE_RE.search(inner):
        for root in roots:
            if str(root) in inner:
                yield root


def _argv_hits(
    argv: list[str], cwd: Path, home: Path, roots: Sequence[Path]
) -> tuple[Path, Iterator[Path]]:
    cleaned = strip_command_wrappers(argv)
    if not cleaned:
        return cwd, iter(())
    name = command_basename(cleaned[0])
    if name in _SHELL_NAMES:
        inner = _shell_inner(cleaned)
        hits = (
            _protected_hits(inner, cwd, home, roots) if inner else iter(())
        )
        return cwd, hits
    targets, next_cwd = _write_targets(name, cleaned[1:], cwd)
    found = [
        hit
        for t in targets
        if (hit := _hits_protected(t, cwd, home, roots)) is not None
    ]
    return next_cwd, iter([*found, *_script_write_hits(name, cleaned, roots)])


def _protected_hits(
    command: str, cwd: Path, home: Path, roots: Sequence[Path]
) -> Iterator[Path]:
    for segment in iter_shell_segments(command):
        for target in iter_write_redirections(segment):
            hit = _hits_protected(target, cwd, home, roots)
            if hit is not None:
                yield hit
        for argv in split_command_argv(segment):
            cwd, hits = _argv_hits(argv, cwd, home, roots)
            yield from hits


def protected_specialists_reason(
    command: str,
    specialist_dirs: Sequence[Path] = (),
    *,
    cwd: str | Path | None = None,
) -> str:
    """Return a reason when a write targets a protected specialists/ dir."""
    home = Path.home().expanduser().resolve()
    base_cwd = Path(cwd).expanduser() if cwd else Path.cwd()
    roots: list[Path] = []
    for raw_dir in (home / ".nika" / "specialists", *specialist_dirs):
        resolved = raw_dir.expanduser().resolve()
        if resolved.name == "specialists" and resolved not in roots:
            roots.append(resolved)
    for hit in _protected_hits(command, base_cwd, home, roots):
        return (
            f"Protected specialist directory '{hit}' cannot be modified via bash"
        )
    return ""




_PURE_READONLY_COMMANDS = frozenset(
    {
        "ls",
        "cat",
        "head",
        "tail",
        "wc",
        "pwd",
        "tree",
        "stat",
        "file",
        "du",
        "df",
        "echo",
        "printf",
        "true",
        "false",
        "basename",
        "dirname",
        "realpath",
        "readlink",
        "nl",
        "cut",
        "tr",
        "uniq",
        "sort",
        "column",
        "rg",
        "grep",
        "git",
        "pytest",
        "find",
        "jq",
    }
)
_FLAG_DENY_RULES: dict[str, tuple[str, ...]] = {
    "rg": ("--pre", "--pre-glob", "--hostname-bin"),
    "head": ("-f", "-F", "--follow", "--pid", "--retry"),
    "tail": ("-f", "-F", "--follow", "--pid", "--retry"),
    "sort": ("-o", "--output"),
    "tree": ("-o",),
    "du": ("--files0-from",),
    "file": ("-f", "--files-from", "-C", "--compile", "-m", "--magic-file"),
    "find": (
        "-exec",
        "-execdir",
        "-ok",
        "-okdir",
        "-delete",
        "-fprint",
        "-fprint0",
        "-fprintf",
        "-fls",
        "-H",
        "-L",
        "-follow",
    ),
}
_GIT_READONLY_SUBS = frozenset(
    {
        "status",
        "log",
        "diff",
        "show",
        "rev-parse",
        "ls-files",
        "ls-tree",
        "describe",
        "shortlog",
        "blame",
        "grep",
        "cat-file",
        "branch",
        "remote",
    }
)
_GIT_VALUE_GLOBAL = frozenset(
    {"-C", "--git-dir", "--work-tree", "--namespace", "--super-prefix"}
)
_GIT_DENY_GLOBAL = frozenset(
    {"-c", "--config-env", "--exec-path", "--upload-pack"}
)
_GIT_WRITE_FLAGS = (
    "--output",
    "--ext-diff",
    "--textconv",
    "--no-index",
)
_GIT_BRANCH_WRITE_FLAGS = frozenset(
    {
        "-d",
        "-D",
        "-m",
        "-M",
        "-c",
        "-C",
        "-f",
        "-u",
        "--delete",
        "--move",
        "--copy",
        "--edit-description",
        "--set-upstream-to",
        "--unset-upstream",
        "--track",
        "--no-track",
        "--create-reflog",
        "--force",
    }
)
_SHELL_OPERATORS = frozenset({"&", "(", ")", "|&", ";;", ";&"})


def _flag_present(args: Sequence[str], flags: Sequence[str]) -> bool:
    for arg in args:
        if arg == "--":
            break
        if _arg_matches_flag(arg, flags):
            return True
    return False


def _arg_matches_flag(arg: str, flags: Sequence[str]) -> bool:
    for flag in flags:
        if arg == flag or arg.startswith(flag + "="):
            return True
        if (
            len(flag) == 2
            and flag.startswith("-")
            and arg.startswith("-")
            and not arg.startswith("--")
            and flag[1] in arg[1:]
        ):
            return True
    return False


def _shell_tokens(command: str) -> list[str] | None:
    import shlex

    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=";&|<>()\n")
        lex.whitespace_split = True
        lex.commenters = "#"
        return list(lex)
    except ValueError:
        return None


def _has_shell_meta(command: str) -> bool:
    tokens = _shell_tokens(command)
    if tokens is None:
        return True
    for token in tokens:
        if any(ch in token for ch in "<>"):
            return True
        if token in _SHELL_OPERATORS:
            return True
    return False


def _strip_git_globals(
    args: Sequence[str],
) -> tuple[str, list[str]] | None:
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg == "--":
            idx += 1
            break
        if arg in _GIT_DENY_GLOBAL:
            return None
        if arg in _GIT_VALUE_GLOBAL:
            idx += 2
            continue
        if arg.startswith("-"):
            return None
        break
    if idx >= len(args):
        return None
    return args[idx], list(args[idx + 1 :])


def _git_branch_readonly(rest: Sequence[str]) -> bool:
    for arg in rest:
        if not arg.startswith("-"):
            continue
        if arg in _GIT_BRANCH_WRITE_FLAGS or arg.startswith(
            "--set-upstream-to="
        ):
            return False
    positional = [arg for arg in rest if not arg.startswith("-")]
    return not positional or "-l" in rest or "--list" in rest


def _git_remote_readonly(rest: Sequence[str]) -> bool:
    if not rest:
        return True
    if all(arg in {"-v", "--verbose"} for arg in rest):
        return True
    return rest[0] in {"show", "get-url"} and len(rest) <= 3


def _git_sub_readonly(sub: str, rest: Sequence[str]) -> bool:
    if sub not in _GIT_READONLY_SUBS:
        return False
    if _flag_present(rest, _GIT_WRITE_FLAGS):
        return False
    if sub == "branch":
        return _git_branch_readonly(rest)
    if sub == "remote":
        return _git_remote_readonly(rest)
    return True


def _readonly_git(args: Sequence[str]) -> bool:
    parsed = _strip_git_globals(args)
    if parsed is None:
        return False
    sub, rest = parsed
    return _git_sub_readonly(sub, rest)


def _is_assignment_token(token: str) -> bool:
    if token.startswith("-") or "=" not in token:
        return False
    head, _, _ = token.partition("=")
    if not head or "/" in head:
        return False
    if not (head[0].isalpha() or head[0] == "_"):
        return False
    return head.replace("_", "a").isalnum()


def _readonly_argv(argv: Sequence[str]) -> bool:
    if not argv or _is_assignment_token(argv[0]):
        return False
    name = command_basename(argv[0])
    if name not in _PURE_READONLY_COMMANDS:
        return False
    args = list(argv[1:])
    if name == "git":
        return _readonly_git(args)
    if name == "pytest":
        return "--collect-only" in args
    deny = _FLAG_DENY_RULES.get(name)
    return deny is None or not _flag_present(args, deny)


def is_pure_readonly_bash(command: str) -> bool:
    """Conservative fail-closed check for read-only shell commands.

    Allows only compound commands made entirely of allowlisted read-only
    commands with no redirections, no command substitutions, no shell
    wrappers/assignments, and no write-capable options. Unknown commands,
    interpreters, or parse failures return False.
    """
    if not command or "\x00" in command:
        return False
    if any(sub.strip() for sub in command_substitutions(command)):
        return False
    if list(iter_write_redirections(command)) or _has_shell_meta(command):
        return False
    commands = split_command_argv(command)
    return bool(commands) and all(_readonly_argv(argv) for argv in commands)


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
        raw_cwd = str(arguments.get("cwd") or "").strip()
        protected = protected_specialists_reason(
            command, protected_dirs, cwd=raw_cwd or None
        )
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
