"""Workspace filesystem/bash tools and single-source path sandbox.

Spec / Ownership:
- Single source of truth for read/write path containment, symlink denial,
  `..` traversal denial, and protected behavior-file guards (reused by wiki).
- Owns env-var secret stripping and isolated process-group bash execution.
- JSON Schema types/ranges are validated upstream by nextloop.validate_calls;
  unhandled Path/re/OSError failures pass through ToolRegistry.execute.
"""

from __future__ import annotations

import asyncio
import math
import re
import shlex
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nextloop import (
    Cancelled,
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolOutcome,
    ToolSpec,
)

from .contracts import SpecialistId
from .proc import BoundedProcessResult, run_bounded_process
from .tools import NikaToolRuntime

PROTECTED_LOWER = frozenset(
    {"agents.md", "claude.md", ".agents", "skills", "specialists", ".git"}
)
PROTECTED_ANYWHERE = frozenset({"agents.md", "claude.md", ".git"})

SECRET_PREFIXES = (
    "NIKA_",
    "FEISHU_",
    "POCKET_",
    "OPENAI_",
    "ANTHROPIC_",
    "MOONSHOT_",
    "KIMI_",
    "AWS_",
)
SECRET_SUFFIXES = (
    "_API_KEY",
    "_SECRET",
    "_SECRET_KEY",
    "_TOKEN",
    "_PASSWORD",
    "_KEY",
    "_CREDENTIAL",
    "_CREDENTIALS",
    "_COOKIE",
    "_PRIVATE",
)
SECRET_EXACT_KEYS = frozenset({"SSH_AUTH_SOCK"})
ALLOWED_ENV_KEYS = frozenset({"SAFE_KEY"})


@dataclass(frozen=True)
class WorkspaceMount:
    """Allowed workspace roots, scratch roots, and write-denied subtrees."""

    roots: tuple[Path, ...]
    scratch_roots: tuple[Path, ...] = ()
    denied_write_roots: tuple[Path, ...] = ()


@dataclass(frozen=True)
class _BashLimit:
    """Cancellation event and wall-clock timeout for a bash subprocess."""

    cancel: asyncio.Event
    timeout: float


def _is_secret_env_key(key: str) -> bool:
    up = key.upper()
    if up in ALLOWED_ENV_KEYS:
        return False
    return (
        up in SECRET_EXACT_KEYS
        or up.startswith(SECRET_PREFIXES)
        or up.endswith(SECRET_SUFFIXES)
        or "_CREDENTIAL" in up
    )


def _sanitize_env(base_env: Mapping[str, str]) -> dict[str, str]:
    """Strip provider/channel secrets before spawning child shell processes."""
    return {k: v for k, v in base_env.items() if not _is_secret_env_key(k)}


def _allowed_roots_for(
    runtime: NikaToolRuntime, session_id: str, mount: WorkspaceMount
) -> tuple[Path, ...]:
    """Resolve readable/writable roots for caller (top_talent -> scratch only)."""
    ident = runtime.get_identity(session_id)
    if ident is not None and ident.specialist == SpecialistId.TOP_TALENT:
        return tuple(r.expanduser().resolve() for r in mount.scratch_roots)
    combined = (*mount.roots, *mount.scratch_roots)
    return tuple(r.expanduser().resolve() for r in combined)


def _has_symlink_below_root(matching_root: Path, lexical: Path) -> bool:
    """Detect any symlink component strictly below the outermost root alias."""
    matches = [
        a for a in (lexical, *lexical.parents) if a.resolve() == matching_root
    ]
    if not matches:
        return True
    base = next(
        (a for a in reversed(matches) if not a.is_symlink()), matches[-1]
    )
    rel_parts = lexical.relative_to(base).parts
    return any(
        base.joinpath(*rel_parts[: idx + 1]).is_symlink()
        for idx in range(len(rel_parts))
    )


def _check_protected_rel(rel_parts: Sequence[str], raw_path: str) -> None:
    """Reject writes targeting repo root or protected behavior paths."""
    lowered = [p.lower() for p in rel_parts]
    if not lowered:
        raise PermissionError(f"Cannot overwrite root directory: {raw_path}")
    if lowered[0] in PROTECTED_LOWER or any(
        p in PROTECTED_ANYWHERE for p in lowered
    ):
        raise PermissionError(f"Protected behavior path denied: {raw_path}")


def resolve_read_path(raw_path: str, allowed_roots: Sequence[Path]) -> Path:
    """Resolve a read target and enforce containment within allowed_roots."""
    roots = [r.expanduser().resolve() for r in allowed_roots]
    if not roots or not raw_path.strip():
        raise PermissionError("No permitted read roots or empty path")
    raw = Path(raw_path).expanduser()
    resolved = (raw if raw.is_absolute() else (roots[0] / raw)).resolve()
    if any(resolved == root or root in resolved.parents for root in roots):
        return resolved
    raise PermissionError(f"Path outside allowed roots: {raw_path}")


def resolve_write_path(
    raw_path: str,
    allowed_roots: Sequence[Path],
    denied_roots: Sequence[Path] = (),
) -> Path:
    """Resolve a write target: deny '..', escapes, denied roots, symlinks, protected files."""
    roots = [r.expanduser().resolve() for r in allowed_roots]
    if not roots or not raw_path.strip():
        raise PermissionError("No permitted write roots or empty path")
    raw = Path(raw_path).expanduser()
    if ".." in raw.parts:
        raise PermissionError(f"Parent traversal '..' denied: {raw_path}")
    lexical = raw if raw.is_absolute() else (roots[0] / raw)
    resolved = lexical.resolve()
    matching_root = next((r for r in roots if r in resolved.parents), None)
    if matching_root is None:
        raise PermissionError(f"Write target escapes allowed root: {raw_path}")
    resolved_denied = [d.expanduser().resolve() for d in denied_roots]
    if any(resolved == d or d in resolved.parents for d in resolved_denied):
        raise PermissionError(
            f"Denied write root (use dedicated tool): {raw_path}"
        )
    if lexical.is_symlink() or _has_symlink_below_root(matching_root, lexical):
        raise PermissionError(f"Symlink write denied: {raw_path}")
    _check_protected_rel(resolved.relative_to(matching_root).parts, raw_path)
    return resolved


_BASH_SEPARATORS = frozenset({";", "&&", "||", "&", "|", "|&"})
_BASH_WRITE_REDIRECTS = frozenset({">", ">>", ">|", "&>", "&>>", "<>"})
_BASH_READ_REDIRECTS = frozenset({"<"})
_BASH_FD_REDIRECTS = frozenset({">&", "<&"})
@dataclass(frozen=True)
class _OptionSpec:
    boolean: frozenset[str] = frozenset()
    values: frozenset[str] = frozenset()
    optional_values: frozenset[str] = frozenset()


def _options(
    boolean: Iterable[str] = (),
    values: Iterable[str] = (),
    optional_values: Iterable[str] = (),
) -> _OptionSpec:
    return _OptionSpec(
        frozenset(boolean), frozenset(values), frozenset(optional_values)
    )


_COMMAND_OPTIONS = {
    "echo": _options({"-n", "-e", "-E"}),
    "printf": _options(),
    "pwd": _options({"-L", "-P"}),
    "cd": _options({"-L", "-P"}),
    "test": _options(
        {
            "-e",
            "-f",
            "-d",
            "-r",
            "-w",
            "-x",
            "-s",
            "-L",
            "-h",
            "-p",
            "-S",
            "-b",
            "-c",
            "-u",
            "-g",
            "-k",
            "-O",
            "-G",
            "-N",
            "-nt",
            "-ot",
            "-ef",
            "-eq",
            "-ne",
            "-lt",
            "-le",
            "-gt",
            "-ge",
            "-z",
            "-n",
        }
    ),
    "true": _options(),
    "false": _options(),
    "basename": _options({"-a", "-z", "--multiple", "--zero"}, {"-s", "--suffix"}),
    "dirname": _options({"-z", "--zero"}),
    "ls": _options(
        {
            "-l",
            "-a",
            "-la",
            "-al",
            "-1",
            "-R",
            "-h",
            "-t",
            "-S",
            "-r",
            "-F",
            "-p",
            "-A",
            "-G",
        },
        optional_values={"--color"},
    ),
    "cat": _options(
        {"-n", "-b", "-E", "-T", "-s", "-u", "-v", "-A", "-e", "-t"}
    ),
    "head": _options(
        {"-q", "-v", "-z", "--quiet", "--silent", "--verbose", "--zero-terminated"},
        {"-n", "-c", "--lines", "--bytes"},
    ),
    "tail": _options(
        {
            "-q",
            "-v",
            "-z",
            "-f",
            "-F",
            "--quiet",
            "--silent",
            "--verbose",
            "--zero-terminated",
            "--follow",
            "--retry",
        },
        {
            "-n",
            "-c",
            "--lines",
            "--bytes",
            "--pid",
            "--max-unchanged-stats",
            "--sleep-interval",
        },
    ),
    "wc": _options({"-l", "-w", "-c", "-m", "-L"}),
    "grep": _options(
        {
            "-r",
            "-R",
            "-n",
            "-rn",
            "-i",
            "-v",
            "-l",
            "-L",
            "-c",
            "-o",
            "-h",
            "-H",
            "-q",
            "-s",
            "-F",
            "-E",
            "-G",
            "-P",
            "-x",
            "-w",
            "-z",
            "--null",
        },
        {
            "-e",
            "-f",
            "-m",
            "-A",
            "-B",
            "-C",
            "--include",
            "--exclude",
            "--exclude-dir",
        },
        optional_values={"--color"},
    ),
    "find": _options(
        {
            "-print",
            "-print0",
            "-empty",
            "-prune",
            "-xdev",
            "-mount",
            "-follow",
            "-L",
            "-H",
            "-P",
            "-depth",
            "-d",
            "-s",
            "-true",
            "-false",
            "-not",
            "-o",
            "-or",
            "-a",
            "-and",
            "!",
        },
        {
            "-name",
            "-iname",
            "-path",
            "-ipath",
            "-regex",
            "-iregex",
            "-type",
            "-perm",
            "-links",
            "-user",
            "-group",
            "-size",
            "-mtime",
            "-mmin",
            "-newer",
            "-maxdepth",
            "-mindepth",
        },
    ),
    "readlink": _options({"-f", "-e", "-m", "-n", "-q", "-v", "-s", "-z"}),
    "realpath": _options(
        {"-f", "-e", "-m", "-n", "-q", "-v", "-s", "-z"},
        {"--relative-to", "--relative-base"},
    ),
    "du": _options(
        {"-h", "-k", "-m", "-g", "-s", "-a", "-c", "-x", "-L", "-P"},
        {"-B", "--block-size", "--max-depth", "--exclude"},
    ),
    "mkdir": _options({"-p", "-v"}, {"-m", "--mode"}),
    "rm": _options({"-f", "-r", "-R", "-rf", "-fr", "-d", "-i", "-I", "-v"}),
    "rmdir": _options({"-p", "-v", "--ignore-fail-on-non-empty"}),
    "cp": _options(
        {"-r", "-R", "-a", "-f", "-i", "-n", "-p", "-P", "-L", "-s", "-u", "-v"}
    ),
    "mv": _options(
        {"-r", "-R", "-a", "-f", "-i", "-n", "-p", "-P", "-L", "-s", "-u", "-v"}
    ),
    "touch": _options({"-a", "-m", "-c", "-f", "-h"}, {"-r", "--reference", "-d", "-t"}),
    "ln": _options({"-s", "-f", "-i", "-n", "-v", "-L", "-P"}),
    "pytest": _options(
        {
            "-q",
            "-v",
            "-s",
            "-x",
            "--exitfirst",
            "--collect-only",
            "--co",
            "--version",
            "--help",
            "--disable-warnings",
            "--continue-on-collection-errors",
            "--no-header",
            "--no-summary",
            "-ra",
            "-rA",
            "-rN",
            "-rX",
            "-rx",
            "-rw",
            "-rf",
            "-rE",
            "-rp",
            "-rP",
            "-rB",
            "-rC",
        },
        {"-k", "-m", "--tb", "--maxfail", "--rootdir", "--capture", "--color", "--deselect", "--ignore"},
    ),
}
_COMMAND_OPTIONS["["] = _COMMAND_OPTIONS["test"]
_BASH_ALLOWED_EXECUTABLES = frozenset(_COMMAND_OPTIONS) | {"git"}
_BASH_WRITE_ALL_OPERANDS = frozenset({"mkdir", "rm", "rmdir", "touch"})
_BASH_WRITE_LAST_OPERAND = frozenset({"ln", "mv"})
_BASH_GIT_SAFE_CONFIG_KEYS = frozenset({"color.ui", "safe.directory"})
_GIT_REFLOG_SAFE_ACTIONS = frozenset({"show", "exists", "list"})
_GIT_REFLOG_SAFE_OPTIONS = frozenset(
    {
        "--abbrev-commit",
        "--all",
        "--color",
        "--date",
        "--decorate",
        "--follow",
        "--format",
        "--graph",
        "--grep",
        "--max-count",
        "--name-only",
        "--name-status",
        "--no-abbrev-commit",
        "--no-color",
        "--no-decorate",
        "--no-patch",
        "--numstat",
        "--oneline",
        "--patch",
        "--pretty",
        "--relative-date",
        "--reverse",
        "--root",
        "--shortstat",
        "--stat",
    }
)
_BASH_SAFE_ENV_KEYS = frozenset({"CI", "LANG", "LC_ALL", "NO_COLOR", "TZ"})
_BASH_QUOTED_OR_ESCAPED_RE = re.compile(
    r"'[^']*'|\"(?:\\.|[^\"\\])*\"|\\."
)
_BASH_URL_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://")
_BASH_GIT_READ_ONLY = frozenset(
    {
        "blame",
        "describe",
        "diff",
        "grep",
        "log",
        "ls-files",
        "reflog",
        "rev-parse",
        "shortlog",
        "show",
        "status",
    }
)
_GIT_GLOBAL_OPTIONS = _options(
    {"-P", "--no-pager", "--version", "--help", "--no-replace-objects", "--no-optional-locks"},
    {"-C", "-c", "--config-env", "--git-dir", "--work-tree", "--namespace"},
)
_GIT_LOG_OPTIONS = _options(
    {
        "--all",
        "--all-match",
        "--author-date-order",
        "--abbrev-commit",
        "--basic-regexp",
        "--cached",
        "--staged",
        "--color",
        "--date-order",
        "--decorate",
        "--extended-regexp",
        "--first-parent",
        "--fixed-strings",
        "--follow",
        "--no-follow",
        "--graph",
        "--invert-grep",
        "--log-size",
        "--name-only",
        "--name-status",
        "--no-abbrev-commit",
        "--no-color",
        "--no-patch",
        "--no-renames",
        "--numstat",
        "--oneline",
        "--patch",
        "--perl-regexp",
        "--regexp-ignore-case",
        "--relative-date",
        "--reverse",
        "--root",
        "--shortstat",
        "--stat",
        "--summary",
        "--topo-order",
    },
    {
        "--abbrev",
        "--after",
        "--author",
        "--before",
        "--branches",
        "--color",
        "--committer",
        "--date",
        "--decorate",
        "--exclude",
        "--format",
        "--glob",
        "--grep",
        "--max-count",
        "-n",
        "--pretty",
        "--remotes",
        "--skip",
        "--tags",
        "--unified",
        "-U",
        "-S",
        "-G",
        "--since",
        "--until",
    },
)
_GIT_SUBCOMMAND_OPTIONS = {
    "status": _options(
        {"-s", "--short", "-b", "--branch", "--ignored", "--show-stash", "--no-renames"},
        {"--porcelain", "--untracked-files", "--ignore-submodules", "--find-renames"},
    ),
    "diff": _GIT_LOG_OPTIONS,
    "log": _GIT_LOG_OPTIONS,
    "show": _GIT_LOG_OPTIONS,
    "shortlog": _options(
        _GIT_LOG_OPTIONS.boolean | {"-e", "--email", "-n", "--numbered", "-s", "--summary"},
        _GIT_LOG_OPTIONS.values | {"-w"},
    ),
    "grep": _options(
        {
            "-n",
            "-i",
            "-v",
            "-l",
            "-L",
            "-c",
            "-h",
            "-H",
            "-q",
            "-F",
            "-E",
            "-G",
            "-P",
            "-x",
            "-w",
            "--cached",
            "--no-index",
            "--untracked",
            "--recurse-submodules",
        },
        {"-e", "-f", "-m", "-A", "-B", "-C", "--include", "--exclude", "--exclude-dir", "--threads"},
    ),
    "rev-parse": _options(
        {
            "--verify",
            "--quiet",
            "--short",
            "--abbrev-ref",
            "--symbolic",
            "--symbolic-full-name",
            "--show-toplevel",
            "--show-prefix",
            "--show-cdup",
            "--is-inside-work-tree",
            "--is-inside-git-dir",
            "--is-bare-repository",
            "--is-shallow-repository",
            "--local-env-vars",
        },
        {"--abbrev", "--default", "--disambiguate", "--since", "--until"},
    ),
    "ls-files": _options(
        {
            "-c",
            "--cached",
            "-d",
            "--deleted",
            "-m",
            "--modified",
            "-o",
            "--others",
            "-i",
            "--ignored",
            "-s",
            "--stage",
            "-u",
            "--unmerged",
            "-k",
            "--killed",
            "-z",
            "-t",
            "-v",
            "-f",
            "--full-name",
            "--recurse-submodules",
            "--error-unmatch",
            "--exclude-standard",
        },
        {"--exclude", "--exclude-per-directory", "--exclude-from", "--with-tree"},
    ),
    "blame": _options(
        {
            "-l",
            "-t",
            "-f",
            "-n",
            "--porcelain",
            "--line-porcelain",
            "--incremental",
            "-b",
            "-s",
            "-w",
            "-M",
            "-C",
            "--root",
            "--show-name",
            "--show-number",
            "--show-email",
            "--show-stats",
        },
        {"-L", "--date", "--contents"},
    ),
    "describe": _options(
        {
            "--all",
            "--tags",
            "--contains",
            "--exact-match",
            "--debug",
            "--long",
            "--always",
            "--first-parent",
        },
        {"--abbrev", "--candidates", "--match", "--exclude", "--dirty", "--broken"},
    ),
}
_BASH_SECRET_FILENAMES = frozenset(
    {".env", ".netrc", ".pgpass", "id_dsa", "id_ecdsa", "id_ed25519", "id_rsa"}
)
_BASH_RESERVED_WORDS = frozenset(
    {
        "case",
        "coproc",
        "do",
        "done",
        "elif",
        "else",
        "esac",
        "fi",
        "for",
        "function",
        "if",
        "in",
        "select",
        "then",
        "until",
        "while",
    }
)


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


def _bash_candidate_error(
    candidate: str,
    cwd: Path,
    roots: Sequence[Path],
) -> str | None:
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
    if not _bash_looks_like_path(candidate, cwd):
        return None
    try:
        lexical = Path(candidate).expanduser()
        target = lexical if lexical.is_absolute() else cwd / lexical
        resolved = resolve_read_path(str(target), roots)
    except (OSError, RuntimeError, ValueError) as exc:
        return str(exc)
    return _bash_lexical_path_error(str(resolved))


def _bash_argument_error(
    raw: str,
    cwd: Path,
    roots: Sequence[Path],
) -> str | None:
    for candidate in _bash_path_candidates(raw):
        error = _bash_candidate_error(candidate, cwd, roots)
        if error is not None:
            return error
    return None


@dataclass(frozen=True)
class _BashGuard:
    cwd: Path
    roots: tuple[Path, ...]
    denied_roots: tuple[Path, ...]


def _bash_write_target_error(raw_target: str, guard: _BashGuard) -> str | None:
    error = _bash_lexical_path_error(raw_target)
    if error is not None:
        return error
    if _BASH_URL_SCHEME_RE.match(raw_target) is not None:
        return "URL schemes are denied as local write targets"
    try:
        lexical = Path(raw_target).expanduser()
        target = lexical if lexical.is_absolute() else guard.cwd / lexical
        resolve_write_path(str(target), guard.roots, guard.denied_roots)
    except (OSError, RuntimeError, ValueError) as exc:
        return str(exc)
    return None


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
    operator: str,
    raw_target: str,
    cwd: Path,
    roots: Sequence[Path],
    denied_roots: Sequence[Path],
) -> str | None:
    error = _bash_lexical_path_error(raw_target)
    if error is not None:
        return error
    if _BASH_URL_SCHEME_RE.match(raw_target) is not None:
        return "URL schemes are denied as redirection targets"
    try:
        lexical = Path(raw_target).expanduser()
        target = lexical if lexical.is_absolute() else cwd / lexical
        if operator in _BASH_WRITE_REDIRECTS:
            resolve_write_path(str(target), roots, denied_roots)
        else:
            resolve_read_path(str(target), roots)
    except (OSError, RuntimeError, ValueError) as exc:
        return str(exc)
    return None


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


@dataclass(frozen=True)
class _BashRedirectResult:
    next_index: int
    error: str | None = None


def _bash_redirect_at(
    tokens: Sequence[str],
    index: int,
    cwd: Path,
    roots: Sequence[Path],
    denied_roots: Sequence[Path],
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
    error = _bash_redirect_error(operator, target, cwd, roots, denied_roots)
    return _BashRedirectResult(index + 2, error)


def _split_bash_commands(
    tokens: Sequence[str],
    cwd: Path,
    roots: Sequence[Path],
    denied_roots: Sequence[Path],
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
        redirect = _bash_redirect_at(tokens, index, cwd, roots, denied_roots)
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
            error = _bash_argument_error(argument, guard.cwd, guard.roots)
            if error is not None:
                return error
    return None


def _has_unquoted_glob(command: str) -> bool:
    unquoted = _BASH_QUOTED_OR_ESCAPED_RE.sub("", command)
    return any(char in unquoted for char in ("*", "?", "[", "]"))


def _validate_bash_command(
    command: str,
    cwd: Path,
    roots: Sequence[Path],
    denied_roots: Sequence[Path],
) -> str | None:
    if any(char in command for char in ("\x00", "\n", "\r", "`")):
        return "Multiline commands, NUL bytes, and backticks are denied"
    if _has_unquoted_glob(command):
        return "Unquoted shell globbing is denied in host bash"
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.commenters = ""
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError as exc:
        return f"Invalid shell syntax: {exc}"
    error = _bash_tokens_error(tokens)
    if error is not None:
        return error
    commands, error = _split_bash_commands(tokens, cwd, roots, denied_roots)
    if error is not None:
        return error
    guard = _BashGuard(cwd, tuple(roots), tuple(denied_roots))
    return _bash_commands_error(commands, guard)


def _apply_edit(target: Path, old_text: str, new_text: str) -> Completed:
    """Replace an exact unique block in target; fail if missing or ambiguous."""
    if not target.is_file():
        return Completed(f"File not found: {target}", is_error=True)
    content = target.read_text(encoding="utf-8")
    occurrences = content.count(old_text)
    if occurrences == 0:
        return Completed("old_text not found in file", is_error=True)
    if occurrences > 1:
        return Completed(
            f"old_text matched {occurrences} times; add context", is_error=True
        )
    target.write_text(content.replace(old_text, new_text, 1), encoding="utf-8")
    return Completed(f"Edited {target}")


def _grep_single_file(
    file_path: Path, rx: re.Pattern[str], max_hits: int = 60
) -> list[str]:
    lines = file_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    hits: list[str] = []
    for idx, line in enumerate(lines, start=1):
        if not rx.search(line):
            continue
        hits.append(f"{file_path}:L{idx}: {line.strip()[:140]}")
        if len(hits) >= max_hits:
            break
    return hits


def _collect_grep_files(target: Path) -> list[Path]:
    """Collect regular non-symlink, non-.git files under target."""
    if target.is_file():
        return [] if target.is_symlink() else [target]
    root = target.resolve()
    return [
        f
        for f in sorted(root.rglob("*"))
        if not f.is_symlink()
        and not _has_symlink_below_root(root, f)
        and f.is_file()
        and ".git" not in f.relative_to(root).parts
    ]


def _run_grep_sync(target: Path, pattern: str) -> Completed:
    """Search regex pattern across regular files; invalid regex propagates."""
    rx = re.compile(pattern)
    hits: list[str] = []
    for f in _collect_grep_files(target):
        try:
            if f.stat().st_size > 2 * 1024 * 1024:
                continue
            hits.extend(_grep_single_file(f, rx, 60 - len(hits)))
        except OSError:
            continue
        if len(hits) >= 60:
            break
    if not hits:
        return Completed(f"No matches for pattern: {pattern}")
    return Completed("\n".join(hits[:60]))


def _decode_bash_result(result: BoundedProcessResult) -> Completed:
    combined = (result.stdout[:32_000] + result.stderr[:32_000]).strip()
    return Completed(
        combined or f"(exit {result.returncode})",
        is_error=(result.returncode != 0),
    )


async def _run_bash_command(
    command: str,
    cwd: Path,
    clean_env: Mapping[str, str],
    limit: _BashLimit,
) -> ToolOutcome:
    """Execute bash in a new session; SIGKILL entire pgid on cancel or timeout."""
    result = await run_bounded_process(
        ["/bin/bash", "-lc", command],
        cwd=cwd,
        env=clean_env,
        max_seconds=limit.timeout,
        cancel=limit.cancel,
    )
    if result.cancelled:
        return Cancelled(
            settled=True, partial_content="Command cancelled; pgid killed"
        )
    if result.timed_out:
        return Completed(
            f"Command timed out after {limit.timeout}s (process group killed)",
            is_error=True,
        )
    return _decode_bash_result(result)


WRITE_SPEC = ToolSpec(
    name="write",
    description="Create or overwrite a file inside the allowed workspace.",
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1},
            "content": {"type": "string"},
        },
        "required": ["path", "content"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)

EDIT_SPEC = ToolSpec(
    name="edit",
    description="Replace an exact unique text block in a workspace file.",
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1},
            "old_text": {"type": "string", "minLength": 1},
            "new_text": {"type": "string"},
        },
        "required": ["path", "old_text", "new_text"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)

GREP_SPEC = ToolSpec(
    name="grep",
    description="Search regex pattern across allowed workspace files.",
    parameters={
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "minLength": 1},
            "path": {"type": "string"},
        },
        "required": ["pattern"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.PARALLEL,
    effect=ToolEffect.READ_ONLY,
)

BASH_SPEC = ToolSpec(
    name="bash",
    description="Run a shell command in an isolated process group inside workspace.",
    parameters={
        "type": "object",
        "properties": {
            "command": {"type": "string", "minLength": 1},
            "cwd": {"type": "string"},
            "timeout_seconds": {
                "type": ["number", "null"],
                "minimum": 0.1,
                "maximum": 300,
            },
        },
        "required": ["command"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)


class _WorkspaceToolSet:
    """Handlers for write/edit/grep/bash; schema-validated args trusted upstream."""

    def __init__(
        self,
        runtime: NikaToolRuntime,
        mount: WorkspaceMount,
        clean_env: Mapping[str, str],
    ) -> None:
        self._runtime = runtime
        self._mount = mount
        self._env = clean_env

    def write(self, args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        roots = _allowed_roots_for(self._runtime, ctx.session_id, self._mount)
        target = resolve_write_path(
            str(args["path"]), roots, self._mount.denied_write_roots
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(args["content"]), encoding="utf-8")
        return Completed(f"Wrote {target}")

    def edit(self, args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        roots = _allowed_roots_for(self._runtime, ctx.session_id, self._mount)
        target = resolve_write_path(
            str(args["path"]), roots, self._mount.denied_write_roots
        )
        return _apply_edit(target, str(args["old_text"]), str(args["new_text"]))

    async def grep(
        self, args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        roots = _allowed_roots_for(self._runtime, ctx.session_id, self._mount)
        raw_p = str(args.get("path") or "") or (str(roots[0]) if roots else "")
        target = resolve_read_path(raw_p, roots)
        return await asyncio.to_thread(
            _run_grep_sync, target, str(args["pattern"])
        )

    async def bash(
        self, args: Mapping[str, Any], ctx: ToolContext
    ) -> ToolOutcome:
        raw_timeout = args.get("timeout_seconds")
        timeout = 30.0 if raw_timeout is None else float(raw_timeout)
        if not math.isfinite(timeout):
            raise ValueError("timeout_seconds must be finite")
        roots = _allowed_roots_for(self._runtime, ctx.session_id, self._mount)
        raw_cwd = str(args.get("cwd") or "") or (str(roots[0]) if roots else "")
        cwd = resolve_read_path(raw_cwd, roots)
        if not cwd.is_dir():
            return Completed(f"cwd is not a directory: {cwd}", is_error=True)
        guard_error = _validate_bash_command(
            str(args["command"]),
            cwd,
            roots,
            self._mount.denied_write_roots,
        )
        if guard_error is not None:
            return Completed(f"[BASH_BLOCKED] {guard_error}", is_error=True)
        limit = _BashLimit(cancel=ctx.cancel, timeout=timeout)
        return await _run_bash_command(
            str(args["command"]), cwd, self._env, limit
        )


def register_workspace_tools(
    runtime: NikaToolRuntime,
    mount: WorkspaceMount,
    *,
    base_env: Mapping[str, str] | None = None,
) -> None:
    """Register write/edit/grep/bash with sanitized subprocess environment."""
    clean_env = _sanitize_env(
        base_env if base_env is not None else {"PATH": "/usr/bin:/bin"}
    )
    toolset = _WorkspaceToolSet(runtime, mount, clean_env)
    runtime.register(WRITE_SPEC, toolset.write)
    runtime.register(EDIT_SPEC, toolset.edit)
    runtime.register(GREP_SPEC, toolset.grep)
    runtime.register(BASH_SPEC, toolset.bash)
