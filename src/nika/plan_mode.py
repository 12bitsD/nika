"""Plan Mode: read-only tool veto, strict bash grammar, and submit_plan.

Trust boundary: user-installed lifecycle hooks (pre_tool_use / turn_start /
turn_end) are trusted host executables configured by the owner and run outside
tool-level vetoes; Plan Mode constrains all model-invoked tools and shards.
"""

from __future__ import annotations

import hashlib
import re
import shlex
from collections.abc import Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nextloop import (
    Completed,
    ToolCall,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
    ValidatedCall,
)

from .contracts import ApprovalScope, ExecutionMode, ReportStatus, TaskKind

if TYPE_CHECKING:
    from .db import NikaLedger
    from .tools import NikaToolRuntime

PLAN_ALLOWED_ORCH = frozenset(
    {"submit_plan", "report_task", "message_peer", "consult_peer"}
)
PLAN_HARD_DENY = frozenset(
    {"write", "edit", "batch_edit", "git_host_push", "wiki_propose_or_write"}
)
PLAN_VETO_CHECKED: ContextVar[bool] = ContextVar(
    "nika_plan_veto_checked", default=False
)
PLAN_BASH_GRANT_USED: ContextVar[str] = ContextVar(
    "nika_plan_bash_grant_used", default=""
)
PLAN_MODE_VETO_TEXT = (
    "[PLAN_MODE] Plan Mode is read-only. Explore with read-only tools and "
    "call submit_plan(plan=...) when the implementation plan is ready."
)

_READONLY_BINS = frozenset(
    {
        "pwd", "ls", "cat", "head", "tail", "wc", "grep", "rg", "find",
        "stat", "du", "df", "diff", "jq", "basename", "dirname",
        "readlink", "echo",
    }
)
_GIT_READONLY_SUBCOMMANDS = frozenset(
    {
        "status", "log", "diff", "show", "branch", "tag", "ls-files",
        "rev-parse", "describe", "blame", "grep", "shortlog", "ls-tree",
        "cat-file",
    }
)
_GIT_DIFF_SUBCOMMANDS = frozenset(
    {"log", "show", "diff", "blame", "shortlog"}
)
_GIT_SAFE_GLOBALS = frozenset({"--no-pager", "--no-optional-locks"})
_GIT_INJECT_PREFIX = (
    "git",
    "--no-optional-locks",
    "--no-pager",
    "-c", "core.pager=cat",
    "-c", "core.fsmonitor=false",
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.attributesFile=/dev/null",
    "-c", "color.ui=false",
    "-c", "core.untrackedCache=false",
    "-c", "core.checkStat=minimal",
    "-c", "gc.auto=0",
    "-c", "diff.external=",
    "-c", "gpg.program=/dev/null",
    "-c", "gpg.ssh.program=/dev/null",
    "-c", "gpg.x509.program=/dev/null",
    "-c", "core.sshCommand=/bin/false",
    "-c", "core.gitProxy=/bin/false",
    "-c", "credential.helper=",
    "-c", "protocol.allow=never",
    "-c", "submodule.recurse=false",
)
_GIT_REF_VALUE_FLAGS = frozenset(
    {
        "--contains", "--no-contains", "--merged", "--no-merged",
        "--points-at", "--sort", "--format",
    }
)
_GIT_TAG_BOOL_FLAGS = frozenset(
    {
        "-l", "--list", "-i", "--ignore-case", "--column", "--no-column",
        "--color", "--no-color",
    }
)
_GIT_BRANCH_BOOL_FLAGS = _GIT_TAG_BOOL_FLAGS | frozenset(
    {"-a", "--all", "-r", "--remotes", "-v", "-vv", "--verbose",
     "--show-current", "-q", "--quiet"}
)
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_TAG_LINES_RE = re.compile(r"^-n\d*$")
_UNQUOTED_HAZARDS = frozenset("$`&<>();{}\n\r\x00")
_QUOTED_HAZARDS = frozenset("$`\n\r\x00")

_ENV_DROP_PREFIXES = (
    "GIT_", "LD_", "PYTHON", "PERL", "RUBY", "NODE_", "BASH_", "SHELLOPTS",
)
_ENV_DROP_EXACT = frozenset(
    {
        "PAGER", "MANPAGER", "LESS", "LESSOPEN", "LESSCLOSE", "LESSEDIT",
        "ENV", "PROMPT_COMMAND", "RIPGREP_CONFIG_PATH", "GREP_OPTIONS",
        "CDPATH", "TMPDIR", "GLOBIGNORE", "FIGNORE", "FPATH", "EDITOR",
        "VISUAL", "PROMPT",
    }
)

SUBMIT_PLAN_SPEC = ToolSpec(
    name="submit_plan",
    description=(
        "在计划模式（Plan Mode）下提交实施方案供用户审批；批准后才会退出"
        "只读模式并执行"
    ),
    parameters={
        "type": "object",
        "properties": {
            "plan": {
                "type": "string",
                "minLength": 1,
                "description": "完整的实施方案（背景、改动文件、步骤、风险）",
            },
            "title": {
                "type": "string",
                "description": "方案简短标题",
            },
        },
        "required": ["plan"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.IDEMPOTENT,
)


@dataclass(frozen=True)
class PlanBashRequest:
    """Canonical server-side tuple bound to a one-shot PLAN_BASH grant."""

    thread_key: str
    session_id: str
    epoch: int
    command: str
    cwd: str
    device: str
    detach: bool

    @property
    def key(self) -> str:
        raw = "\0".join(
            (
                self.thread_key,
                self.session_id,
                str(self.epoch),
                self.command,
                self.cwd,
                self.device,
                str(self.detach),
            )
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class PlanBashVerdict:
    """Classification of a bash call in Plan Mode."""

    allow_readonly: bool
    rewritten: str = ""
    reason: str = ""


def plan_readonly_env(base_env: Mapping[str, str]) -> dict[str, str]:
    """Strip shell/git/pager execution hooks and lock git optional writes."""
    env: dict[str, str] = {}
    for key, value in base_env.items():
        up = key.upper()
        if up in _ENV_DROP_EXACT or up.startswith(_ENV_DROP_PREFIXES):
            continue
        env[key] = value
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_ATTR_NOSYSTEM"] = "1"
    # Point git attributes at the canonical empty tree so repo .gitattributes
    # cannot bind files to malicious filter.* / diff.* external commands.
    env["GIT_ATTR_SOURCE"] = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_PAGER"] = "cat"
    env["PAGER"] = "cat"
    env["LC_ALL"] = "C"
    return env


def _scan_shell_hazards(command: str) -> str | None:
    if not command.strip():
        return "empty command"
    if len(command) > 32768:
        return "command too long"
    quote: str | None = None
    idx = 0
    size = len(command)
    while idx < size:
        ch = command[idx]
        if quote == "'":
            if ch == "'":
                quote = None
            elif ch in "\n\r\x00":
                return "control character in single quotes"
            idx += 1
            continue
        if ch == "\\":
            if idx + 1 >= size:
                return "trailing backslash"
            nxt = command[idx + 1]
            if nxt in "\n\r\x00":
                return "escaped newline"
            if quote is None or nxt in '\\"$`':
                idx += 2
                continue
        if quote == '"':
            if ch == '"':
                quote = None
            elif ch in _QUOTED_HAZARDS:
                return f"forbidden expansion/control char {ch!r}"
            idx += 1
            continue
        if ch in ("'", '"'):
            quote = ch
            idx += 1
            continue
        if ch == "|":
            if idx + 1 < size and command[idx + 1] in ("|", "&"):
                return "forbidden pipe operator"
            idx += 1
            continue
        if ch in _UNQUOTED_HAZARDS:
            return f"forbidden shell operator {ch!r}"
        idx += 1
    if quote is not None:
        return "unbalanced quotes"
    return None


def _option_tokens(tokens: Sequence[str]) -> list[str]:
    out: list[str] = []
    for tok in tokens:
        if tok == "--":
            break
        out.append(tok)
    return out


def _git_ref_listing_safe(sub: str, args: Sequence[str]) -> bool:
    bool_flags = _GIT_TAG_BOOL_FLAGS if sub == "tag" else _GIT_BRANCH_BOOL_FLAGS
    has_list = False
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--":
            tail_args = args[idx + 1 :]
            if any(a != "--" and not a.startswith("-") for a in tail_args):
                if not has_list:
                    return False
            break
        if not tok.startswith("-") or tok == "-":
            if not has_list:
                return False
            idx += 1
            continue
        name = tok.partition("=")[0]
        if name in ("-l", "--list"):
            has_list = True
        if name in _GIT_REF_VALUE_FLAGS:
            if "=" not in tok:
                idx += 1
                if idx >= len(args):
                    return False
            val = tok.partition("=")[2] if "=" in tok else args[idx]
            if "%G" in val:
                return False
        elif tok in bool_flags or name in ("--color", "--column"):
            pass
        elif sub == "tag" and _TAG_LINES_RE.match(tok):
            pass
        else:
            return False
        idx += 1
    return True


def _git_invocation_safe(args: Sequence[str]) -> bool:
    idx = 0
    while idx < len(args) and args[idx].startswith("-"):
        if args[idx] not in _GIT_SAFE_GLOBALS:
            return False
        idx += 1
    if idx >= len(args):
        return False
    sub = args[idx]
    if sub not in _GIT_READONLY_SUBCOMMANDS:
        return False
    if sub in ("branch", "tag"):
        return _git_ref_listing_safe(sub, args[idx + 1 :])
    return _git_subcommand_flags_safe(sub, args[idx + 1 :])


def _has_git_signature_format(args: Sequence[str]) -> bool:
    for idx, tok in enumerate(args):
        if tok == "--":
            break
        if tok.startswith(("--format=", "--pretty=")) and "%G" in tok:
            return True
        if tok in ("--format", "--pretty") and idx + 1 < len(args):
            if "%G" in args[idx + 1]:
                return True
    return False


def _git_subcommand_flags_safe(sub: str, args: Sequence[str]) -> bool:
    if sub == "cat-file" and any(a.startswith("--") for a in args):
        return False
    if sub in ("log", "show", "shortlog") and any(
        a.startswith("-") and len(a) > 1 and a[1:].isdigit() for a in args
    ):
        # Expand `git log -5` into `-n 5` for the shared short-cluster parser.
        expanded: list[str] = []
        for tok in args:
            if tok == "--":
                expanded.extend(args[len(expanded) :])
                break
            if tok.startswith("-") and len(tok) > 1 and tok[1:].isdigit():
                expanded.extend(["-n", tok[1:]])
            else:
                expanded.append(tok)
        args = expanded
    if _has_git_signature_format(args):
        return False
    if not _posix_flags_safe(f"git:{sub}", args):
        return False
    if sub == "show" and any(":" in a for a in args if a != "--"):
        return False
    if sub == "cat-file":
        operands = [a for a in args if not a.startswith("-") or a == "-"]
        if not 1 <= len(operands) <= 2:
            return False
    return True


def _info_attributes_active(path: Path) -> bool:
    if path.is_symlink():
        return True
    if not path.is_file():
        return False
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            return True
    return False


def _resolve_gitdir(start: Path) -> Path | None:
    for cur in (start, *start.parents):
        dotgit = cur / ".git"
        if dotgit.is_dir():
            return dotgit
        if dotgit.is_file():
            raw = dotgit.read_text(encoding="utf-8", errors="replace")[:4096]
            first = raw.splitlines()[0].strip() if raw.splitlines() else ""
            if not first.lower().startswith("gitdir:"):
                return None
            target = Path(first.split(":", 1)[1].strip())
            if target.is_absolute():
                return target.resolve()
            return (cur / target).resolve()
    return None


def _repo_has_info_attributes(raw_cwd: str) -> bool:
    """Detect active $GIT_DIR/info/attributes (incl. worktrees/submodules)."""
    try:
        start = (
            Path(raw_cwd).expanduser().resolve()
            if raw_cwd
            else Path.cwd().resolve()
        )
        probe = start if start.is_dir() else start.parent
        gitdir = _resolve_gitdir(probe)
        if gitdir is None:
            return False
        if _info_attributes_active(gitdir / "info" / "attributes"):
            return True
        commondir_file = gitdir / "commondir"
        if commondir_file.is_file():
            rel = commondir_file.read_text(
                encoding="utf-8", errors="replace"
            ).splitlines()[0].strip()
            if rel:
                common = Path(rel)
                common_dir = (
                    common.resolve()
                    if common.is_absolute()
                    else (gitdir / common).resolve()
                )
                if _info_attributes_active(common_dir / "info" / "attributes"):
                    return True
        return False
    except (OSError, IndexError, ValueError):
        return True


# Positive per-binary flag allowlists:
# Tuple layout: bool_short, req_arg_short, opt_arg_short,
# bool_long, req_arg_long, opt_arg_long.
_FLAG_TABLE: dict[
    str,
    tuple[
        frozenset[str],
        frozenset[str],
        frozenset[str],
        frozenset[str],
        frozenset[str],
        frozenset[str],
    ],
] = {
    "pwd": (frozenset("LP"), frozenset(), frozenset(),
            frozenset({"--logical", "--physical"}), frozenset(), frozenset()),
    "ls": (
        frozenset("alAhrRtS1diFpnQ"),
        frozenset("I"),
        frozenset(),
        frozenset({
            "--all", "--almost-all", "--human-readable", "--reverse",
            "--recursive", "--directory", "--inode", "--numeric-uid-gid",
            "--classify", "--file-type", "--indicator-style=slash",
            "--hide-control-chars", "--show-control-chars", "--quote-name",
            "--literal", "--dereference", "--no-group", "--author",
            "--full-time", "--time=atime", "--time=mtime", "--time=ctime",
            "--sort=none", "--sort=size", "--sort=time", "--sort=extension",
            "--sort=version", "--color=never", "--color=auto", "--color=always",
        }),
        frozenset({"--ignore", "--hide", "--block-size", "--time-style"}),
        frozenset(
            {"--color", "--time", "--sort", "--indicator-style", "--width"}
        ),
    ),
    "cat": (
        frozenset("AnbetsETuv"),
        frozenset(),
        frozenset(),
        frozenset({
            "--number", "--number-nonblank", "--show-all", "--show-ends",
            "--show-tabs", "--show-nonprinting", "--squeeze-blank",
        }),
        frozenset(),
        frozenset(),
    ),
    "head": (
        frozenset("qvz"),
        frozenset("nc"),
        frozenset(),
        frozenset({"--quiet", "--silent", "--verbose", "--zero-terminated"}),
        frozenset({"--lines", "--bytes"}),
        frozenset(),
    ),
    "tail": (
        frozenset("qvz"),
        frozenset("nc"),
        frozenset(),
        frozenset({"--quiet", "--silent", "--verbose", "--zero-terminated"}),
        frozenset({"--lines", "--bytes"}),
        frozenset(),
    ),
    "wc": (
        frozenset("lwmcL"),
        frozenset(),
        frozenset(),
        frozenset({
            "--lines", "--words", "--chars", "--bytes", "--max-line-length",
        }),
        frozenset({"--files0-from"}),
        frozenset(),
    ),
    "grep": (
        frozenset("iwnxvEFrlLcshHnoqbaZPR"),
        frozenset("efmABCdD"),
        frozenset(),
        frozenset({
            "--ignore-case", "--word-regexp", "--line-regexp", "--invert-match",
            "--extended-regexp", "--fixed-strings", "--basic-regexp",
            "--perl-regexp", "--list", "--files-with-matches",
            "--files-without-match", "--count", "--no-filename",
            "--with-filename", "--line-number", "--only-matching", "--quiet",
            "--silent", "--byte-offset", "--recursive",
            "--dereference-recursive",
            "--text", "--binary-files=text", "--binary-files=without-match",
            "--binary-files=binary", "--null", "--null-data", "--no-messages",
            "--color=never", "--color=auto", "--color=always",
        }),
        frozenset({
            "--regexp", "--file", "--max-count", "--after-context",
            "--before-context", "--context", "--include", "--exclude",
            "--exclude-dir", "--exclude-from", "--directories", "--devices",
            "--binary-files", "--label",
        }),
        frozenset({"--color", "--colour"}),
    ),
    "rg": (
        frozenset("iwnxvFslLcShHNoqbaupP0"),
        frozenset("efmABCEgtTjM"),
        frozenset(),
        frozenset({
            "--ignore-case", "--smart-case", "--case-sensitive",
            "--word-regexp",
            "--line-regexp", "--invert-match", "--fixed-strings", "--files",
            "--files-with-matches", "--files-without-match", "--count",
            "--count-matches", "--no-filename", "--with-filename",
            "--line-number", "--column", "--only-matching", "--quiet",
            "--byte-offset", "--hidden", "--no-ignore", "--no-ignore-vcs",
            "--no-ignore-parent", "--no-ignore-dot", "--no-ignore-global",
            "--no-ignore-exclude", "--follow", "--text", "--null",
            "--null-data",
            "--no-messages", "--no-heading", "--heading", "--vimgrep",
            "--json", "--stats", "--trim", "--multiline", "--multiline-dotall",
            "--crlf", "--line-buffered", "--block-buffered", "--passthru",
            "--sort=path", "--sort=modified", "--sort=accessed",
            "--sort=created", "--sortr=path", "--color=never", "--color=auto",
            "--color=always", "--colors=match:none", "--no-config",
        }),
        frozenset({
            "--regexp", "--file", "--max-count", "--after-context",
            "--before-context", "--context", "--glob", "--iglob", "--type",
            "--type-not", "--type-add", "--type-clear", "--threads",
            "--max-depth", "--max-filesize", "--ignore-file",
            "--path-separator",
            "--context-separator", "--field-context-separator",
            "--field-match-separator", "--color", "--colors", "--sort",
            "--sortr", "--binary", "--encoding", "--engine",
        }),
        frozenset({"--colors", "--context-separator"}),
    ),
    "stat": (
        frozenset("Lf"),
        frozenset("c"),
        frozenset(),
        frozenset({"--dereference", "--file-system", "--terse"}),
        frozenset({"--format", "--printf"}),
        frozenset({"--cached"}),
    ),
    "du": (
        frozenset("abchHkLmsPSlD0"),
        frozenset("Bd"),
        frozenset("t"),
        frozenset({
            "--all", "--apparent-size", "--human-readable", "--summarize",
            "--total", "--dereference", "--one-file-system", "--separate-dirs",
            "--null", "--si", "--inodes", "--count-links",
        }),
        frozenset({
            "--max-depth", "--block-size", "--exclude", "--exclude-from",
            "--time", "--time-style", "--threshold",
        }),
        frozenset({"--time"}),
    ),
    "df": (
        frozenset("ahiklmPT"),
        frozenset("Bx"),
        frozenset(),
        frozenset({
            "--all", "--human-readable", "--si", "--inodes", "--local",
            "--portability", "--total", "--sync", "--no-sync",
        }),
        frozenset({"--block-size", "--type", "--exclude-type"}),
        frozenset({"--output"}),
    ),
    "diff": (
        frozenset("ubciwqsrNyZp"),
        frozenset("LW"),
        frozenset("UC"),
        frozenset({
            "--brief", "--report-identical-files", "--recursive", "--new-file",
            "--ignore-case", "--ignore-all-space", "--ignore-space-change",
            "--ignore-blank-lines", "--ignore-cr-at-eol", "--strip-trailing-cr",
            "--no-dereference", "--text", "--side-by-side", "--minimal",
            "--speed-large-files", "--suppress-common-lines",
            "--color=never", "--color=auto", "--color=always",
        }),
        frozenset({
            "--label", "--width", "--exclude", "--exclude-from",
            "--horizon-lines", "--line-format", "--old-line-format",
            "--new-line-format", "--unchanged-line-format",
        }),
        frozenset({"--unified", "--context", "--color"}),
    ),
    "jq": (
        frozenset("rcsMCneaSV"),
        frozenset("f"),
        frozenset(),
        frozenset({
            "--raw-output", "--compact-output", "--slurp",
            "--monochrome-output",
            "--color-output", "--null-input", "--exit-status", "--tab",
            "--sort-keys", "--ascii-output", "--join-output",
            "--raw-output0", "--seq", "--stream", "--unbuffered",
        }),
        frozenset({
            "--arg", "--argjson", "--slurpfile", "--rawfile", "--argfile",
            "--from-file", "--indent",
        }),
        frozenset(),
    ),
    "basename": (
        frozenset("az"),
        frozenset("s"),
        frozenset(),
        frozenset({"--multiple", "--zero"}),
        frozenset({"--suffix"}),
        frozenset(),
    ),
    "dirname": (
        frozenset("z"),
        frozenset(),
        frozenset(),
        frozenset({"--zero"}),
        frozenset(),
        frozenset(),
    ),
    "readlink": (
        frozenset("femnqvzsz"),
        frozenset(),
        frozenset(),
        frozenset({
            "--canonicalize", "--canonicalize-existing",
            "--canonicalize-missing", "--no-newline", "--quiet", "--silent",
            "--verbose", "--zero",
        }),
        frozenset(),
        frozenset(),
    ),
}

_FlagTuple = tuple[
    frozenset[str],
    frozenset[str],
    frozenset[str],
    frozenset[str],
    frozenset[str],
    frozenset[str],
]

_GIT_LOG_FLAGS: _FlagTuple = (
    frozenset("puszrmcibtN"),
    frozenset("nLSG"),
    frozenset("UCM"),
    frozenset(
        {
            "--oneline", "--stat", "--shortstat", "--numstat", "--summary",
            "--name-only", "--name-status", "--patch", "--no-patch", "--raw",
            "--decorate", "--no-decorate", "--decorate=short",
            "--decorate=full",
            "--decorate=no", "--graph", "--all", "--branches", "--tags",
            "--remotes", "--no-merges", "--merges", "--first-parent",
            "--follow", "--reverse", "--topo-order", "--date-order",
            "--author-date-order", "--abbrev-commit", "--no-abbrev-commit",
            "--abbrev", "--full-diff", "--compact-summary", "--root",
            "--boundary", "--cherry-pick", "--cherry-mark", "--left-right",
            "--ignore-all-space", "--ignore-space-change",
            "--ignore-blank-lines", "--ignore-cr-at-eol", "--minimal",
            "--patience", "--histogram", "--relative", "--no-relative",
            "--no-renames", "--no-color", "--color=never", "--no-notes",
            "--show-notes", "--all-match", "--invert-grep",
            "--regexp-ignore-case", "--basic-regexp", "--extended-regexp",
            "--fixed-strings", "--perl-regexp", "--date=short", "--date=iso",
            "--date=iso-strict", "--date=rfc", "--date=relative",
            "--date=unix", "--date=raw", "--date=human", "--date=default",
            "--pretty=oneline", "--pretty=short", "--pretty=medium",
            "--pretty=full", "--pretty=fuller", "--pretty=reference",
            "--pretty=raw", "--format=oneline", "--diff-merges=off",
            "--diff-merges=on", "--diff-merges=first-parent",
        }
    ),
    frozenset(
        {
            "--max-count", "--skip", "--since", "--after", "--until",
            "--before", "--author", "--committer", "--grep", "--format",
            "--pretty", "--abbrev", "--date", "--encoding", "--exclude",
            "--glob", "--branches", "--tags", "--remotes", "--max-parents",
            "--min-parents", "--diff-filter", "--find-renames",
            "--find-copies", "--unified",
        }
    ),
    frozenset(
        {"--unified", "--decorate", "--color", "--word-diff", "--abbrev"}
    ),
)

_GIT_FLAG_TABLE: dict[str, _FlagTuple] = {
    "git:log": _GIT_LOG_FLAGS,
    "git:show": _GIT_LOG_FLAGS,
    "git:shortlog": (
        frozenset("nsewc"),
        frozenset("n"),
        frozenset(),
        frozenset(
            {
                "--numbered", "--summary", "--email", "--committer",
                "--group=author", "--group=committer", "--all", "--branches",
                "--tags", "--remotes", "--no-merges", "--merges",
                "--first-parent", "--reverse", "--topo-order", "--date-order",
                "--no-color",
            }
        ),
        frozenset(
            {
                "--group", "--format", "--max-count", "--skip", "--since",
                "--after", "--until", "--before", "--author", "--committer",
                "--grep", "--branches", "--tags", "--remotes", "--glob",
                "--exclude",
            }
        ),
        frozenset(),
    ),
    "git:diff": (
        frozenset("puszriwbaqR"),
        frozenset("SG"),
        frozenset("UMC"),
        frozenset(
            {
                "--stat", "--shortstat", "--numstat", "--summary",
                "--name-only",
                "--name-status", "--patch", "--no-patch", "--raw", "--cached",
                "--staged", "--quiet", "--exit-code", "--no-index",
                "--ignore-all-space", "--ignore-space-change",
                "--ignore-blank-lines", "--ignore-cr-at-eol", "--minimal",
                "--patience", "--histogram", "--relative", "--no-relative",
                "--no-renames", "--no-color", "--color=never", "--color-moved",
                "--color-moved=plain", "--color-moved=no", "--check",
                "--compact-summary", "--binary", "--full-index", "--abbrev",
            }
        ),
        frozenset(
            {
                "--unified", "--diff-filter", "--find-renames", "--find-copies",
                "--stat-width", "--stat-name-width", "--stat-count",
                "--stat-graph-width", "--word-diff-regex",
            }
        ),
        frozenset(
            {
                "--unified", "--color", "--word-diff", "--abbrev",
                "--submodule", "--ignore-submodules",
            }
        ),
    ),
    "git:status": (
        frozenset("sbvzM"),
        frozenset(),
        frozenset("u"),
        frozenset(
            {
                "--short", "--branch", "--porcelain", "--porcelain=v1",
                "--porcelain=v2", "--long", "--null", "--ignored",
                "--ignored=matching", "--ignored=traditional", "--ahead-behind",
                "--no-ahead-behind", "--renames", "--no-renames",
                "--untracked-files=no", "--untracked-files=normal",
                "--untracked-files=all", "--show-stash", "--no-color",
                "--color=never",
            }
        ),
        frozenset(),
        frozenset(
            {
                "--porcelain", "--ignored", "--untracked-files",
                "--ignore-submodules", "--column", "--color",
            }
        ),
    ),
    "git:grep": (
        frozenset("niIwvEFGPlLchHpqza"),
        frozenset("efmABC"),
        frozenset(),
        frozenset(
            {
                "--line-number", "--ignore-case", "--invert-match",
                "--word-regexp", "--extended-regexp", "--fixed-strings",
                "--basic-regexp", "--perl-regexp", "--files-with-matches",
                "--files-without-match", "--name-only", "--count",
                "--no-filename", "--with-filename", "--quiet", "--cached",
                "--untracked", "--no-index", "--text", "--null", "--break",
                "--heading", "--all-match", "--full-name", "--no-color",
                "--color=never", "--function-context",
            }
        ),
        frozenset(
            {
                "--regexp", "--file", "--max-count", "--after-context",
                "--before-context", "--context", "--threads", "--max-depth",
            }
        ),
        frozenset({"--context", "--color"}),
    ),
    "git:ls-files": (
        frozenset("cdmoisuktvfze"),
        frozenset(),
        frozenset(),
        frozenset(
            {
                "--cached", "--deleted", "--modified", "--others", "--ignored",
                "--stage", "--unmerged", "--killed", "--directory",
                "--no-empty-directory", "--error-unmatch", "--full-name",
                "--abbrev", "--debug", "--eol", "--deduplicate", "--sparse",
                "--exclude-standard",
            }
        ),
        frozenset(
            {
                "--exclude", "--exclude-from", "--exclude-per-directory",
                "--with-tree", "--abbrev",
            }
        ),
        frozenset({"--abbrev"}),
    ),
    "git:rev-parse": (
        frozenset("qsv"),
        frozenset(),
        frozenset(),
        frozenset(
            {
                "--verify", "--short", "--quiet", "--is-inside-work-tree",
                "--is-inside-git-dir", "--is-bare-repository",
                "--is-shallow-repository", "--show-toplevel", "--show-prefix",
                "--show-cdup", "--git-dir", "--absolute-git-dir",
                "--git-common-dir", "--show-object-format", "--abbrev-ref",
                "--symbolic", "--symbolic-full-name", "--all", "--branches",
                "--tags", "--remotes", "--not", "--sq", "--local-env-vars",
                "--path-format=absolute", "--path-format=relative",
            }
        ),
        frozenset(
            {
                "--abbrev-ref", "--short", "--default", "--prefix",
                "--symbolic-full-name", "--branches", "--tags", "--remotes",
                "--glob", "--exclude", "--disambiguate",
            }
        ),
        frozenset(
            {"--short", "--abbrev-ref", "--symbolic-full-name", "--path-format"}
        ),
    ),
    "git:describe": (
        frozenset(),
        frozenset(),
        frozenset(),
        frozenset(
            {
                "--long", "--always", "--tags", "--all", "--exact-match",
                "--first-parent", "--contains", "--debug",
            }
        ),
        frozenset({"--abbrev", "--candidates", "--match", "--exclude"}),
        frozenset({"--dirty", "--broken", "--abbrev"}),
    ),
    "git:blame": (
        frozenset("bwseptnfc"),
        frozenset("LS"),
        frozenset("MC"),
        frozenset(
            {
                "--line-porcelain", "--porcelain", "--incremental",
                "--show-name",
                "--show-number", "--suppress", "--show-email", "--show-stats",
                "--root", "--show-timestamp", "--date=iso", "--date=short",
                "--date=unix", "--date=raw", "--date=relative", "--minimal",
                "--patience", "--histogram", "--abbrev", "--no-color",
                "--color-lines", "--color-by-age",
            }
        ),
        frozenset(
            {
                "--date", "--abbrev", "--ignore-rev", "--ignore-revs-file",
                "--contents",
            }
        ),
        frozenset({"--date", "--abbrev"}),
    ),
    "git:ls-tree": (
        frozenset("drtlz"),
        frozenset(),
        frozenset(),
        frozenset(
            {
                "--full-name", "--full-tree", "--name-only", "--name-status",
                "--object-only", "--long", "--abbrev",
            }
        ),
        frozenset({"--format", "--abbrev"}),
        frozenset({"--abbrev"}),
    ),
    "git:cat-file": (
        frozenset("ptse"),
        frozenset(),
        frozenset(),
        frozenset(),
        frozenset(),
        frozenset(),
    ),
}

_FIND_BOOL_PREDICATES = frozenset(
    {
        "-H", "-L", "-P", "-O0", "-O1", "-O2", "-O3",
        "-depth", "-d", "-empty", "-readable", "-writable", "-executable",
        "-xdev", "-mount", "-noleaf", "-follow", "-ignore_readdir_race",
        "-noignore_readdir_race", "-prune", "-quit", "-print", "-print0",
        "-ls", "-true", "-false", "-not", "!", "-a", "-and", "-o", "-or",
        "(", ")", "-warn", "-nowarn", "-daystart", "-nostdout",
    }
)
_FIND_ARG_PREDICATES = frozenset(
    {
        "-type", "-xtype", "-name", "-iname", "-path", "-ipath",
        "-wholename", "-iwholename", "-lname", "-ilname",
        "-maxdepth", "-mindepth", "-perm", "-user", "-group", "-uid", "-gid",
        "-size", "-mtime", "-mmin", "-atime", "-amin", "-ctime", "-cmin",
        "-newer", "-anewer", "-cnewer", "-newermt", "-newerat", "-newerct",
        "-newerXY", "-links", "-inum", "-samefile", "-regex", "-iregex",
        "-regextype", "-printf", "-used", "-fstype",
    }
)


def _find_args_safe(args: Sequence[str]) -> bool:
    in_expr = False
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if not in_expr and not tok.startswith(("-", "!", "(")):
            idx += 1
            continue
        in_expr = True
        if tok in _FIND_BOOL_PREDICATES:
            idx += 1
            continue
        if tok in _FIND_ARG_PREDICATES:
            if idx + 1 >= len(args):
                return False
            idx += 2
            continue
        return False
    return True


def _echo_args_safe(args: Sequence[str]) -> bool:
    for tok in _option_tokens(args):
        if not tok.startswith("-") or tok == "-":
            break
        if tok in ("--help", "--version") or set(tok[1:]) - set("neE"):
            # POSIX/bare `echo` has no other flags; non-flag words print as-is,
            # but reject option-looking unknowns so callers stay unambiguous.
            return False
    return True


def _posix_flags_safe(prog: str, args: Sequence[str]) -> bool:
    table = _GIT_FLAG_TABLE if prog.startswith("git:") else _FLAG_TABLE
    b_short, a_short, o_short, b_long, a_long, o_long = table[prog]
    if "--help" in args or "-h" in args:
        return False
    if "--version" in args and prog != "ls":
        return False
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--":
            return True
        if not tok.startswith("-") or tok == "-":
            idx += 1
            continue
        if prog in ("head", "tail") and tok[1:].isdigit():
            # Traditional `head -20` / `tail -5` line-count shorthand.
            idx += 1
            continue
        if tok.startswith("--"):
            name, sep, _ = tok.partition("=")
            if sep:
                if tok in b_long or name in a_long or name in o_long:
                    idx += 1
                    continue
                return False
            if name in b_long:
                idx += 1
                continue
            if name in a_long:
                if idx + 1 >= len(args):
                    return False
                idx += 2
                continue
            if name in o_long:
                idx += 1
                continue
            return False
        # Short option cluster: expand char-by-char; arg-taking short flags
        # consume the remainder of the cluster or the next argv token.
        pos = 1
        consumed_next = False
        while pos < len(tok):
            ch = tok[pos]
            if ch in b_short:
                pos += 1
                continue
            if ch in a_short:
                if pos + 1 == len(tok):
                    consumed_next = True
                break
            if ch in o_short:
                break
            return False
        if consumed_next:
            if idx + 1 >= len(args):
                return False
            idx += 2
        else:
            idx += 1
    return True


def _binary_stage_safe(prog: str, args: Sequence[str]) -> bool:
    if prog == "find":
        return _find_args_safe(args)
    if prog == "echo":
        return _echo_args_safe(args)
    return _posix_flags_safe(prog, args)


def _rewrite_git_args(sub: str, rest: Sequence[str]) -> list[str]:
    tail = list(rest)
    if sub in _GIT_DIFF_SUBCOMMANDS:
        guards = ["--no-ext-diff", "--no-textconv"]
        if "--" in tail:
            sep = tail.index("--")
            tail = [*tail[:sep], *guards, *tail[sep:]]
        else:
            tail.extend(guards)
    return [sub, *tail]


def _rewrite_stage(stage: Sequence[str]) -> list[str]:
    if stage[0] != "git":
        return list(stage)
    idx = 1
    while idx < len(stage) and stage[idx] in _GIT_SAFE_GLOBALS:
        idx += 1
    sub = stage[idx]
    return [
        *_GIT_INJECT_PREFIX,
        *_rewrite_git_args(sub, stage[idx + 1 :]),
    ]


def classify_plan_bash(
    command: str,
    *,
    device: str = "",
    detach: bool = False,
    cwd: str = "",
) -> PlanBashVerdict:
    """Classify a bash call; only pure 1-4 stage read-only pipes auto-pass."""
    if detach or (device.strip() and device.strip() != "local"):
        return PlanBashVerdict(False, reason="remote/detach requires grant")
    hazard = _scan_shell_hazards(command)
    if hazard is not None:
        return PlanBashVerdict(False, reason=hazard)
    lex = shlex.shlex(command, posix=True, punctuation_chars="|")
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        tokens = list(lex)
    except ValueError as exc:
        return PlanBashVerdict(False, reason=f"parse error: {exc}")
    stages: list[list[str]] = [[]]
    for tok in tokens:
        if tok == "|":
            stages.append([])
        elif tok and set(tok) == {"|"}:
            return PlanBashVerdict(False, reason="invalid pipe token")
        else:
            stages[-1].append(tok)
    if not 1 <= len(stages) <= 4 or any(not st for st in stages):
        return PlanBashVerdict(False, reason="invalid pipeline arity")
    for stage in stages:
        prog = stage[0]
        if _ENV_ASSIGN_RE.match(prog):
            return PlanBashVerdict(False, reason="env assignment forbidden")
        if "/" in prog or prog in (".", ".."):
            return PlanBashVerdict(False, reason="bare executable required")
        if prog == "git":
            if not _git_invocation_safe(stage[1:]):
                return PlanBashVerdict(False, reason="unsafe git arguments")
            continue
        if prog not in _READONLY_BINS:
            return PlanBashVerdict(False, reason=f"{prog} not allowlisted")
        if not _binary_stage_safe(prog, stage[1:]):
            return PlanBashVerdict(False, reason=f"unsafe {prog} arguments")
    if any(st[0] == "git" for st in stages) and _repo_has_info_attributes(cwd):
        return PlanBashVerdict(
            False, reason="repo .git/info/attributes requires grant"
        )
    rewritten = " | ".join(shlex.join(_rewrite_stage(st)) for st in stages)
    return PlanBashVerdict(True, rewritten=rewritten)


def build_plan_bash_request(
    runtime: NikaToolRuntime,
    session_id: str,
    arguments: Mapping[str, Any],
) -> PlanBashRequest | None:
    """Build the canonical server-side request tuple for a bash call."""
    ident = runtime.get_identity(session_id)
    if ident is None or not ident.thread_key:
        return None
    device = str(arguments.get("device") or "").strip() or "local"
    raw_cwd = str(arguments.get("cwd") or "").strip()
    if device == "local":
        cwd = (
            str(Path(raw_cwd).expanduser().resolve())
            if raw_cwd
            else str(Path.cwd().resolve())
        )
    else:
        cwd = raw_cwd or "."
    return PlanBashRequest(
        thread_key=ident.thread_key,
        session_id=session_id,
        epoch=runtime.plan_epoch(ident.thread_key),
        command=str(arguments.get("command") or "").strip(),
        cwd=cwd,
        device=device,
        detach=bool(arguments.get("detach", False)),
    )


def plan_mode_guard(
    runtime: NikaToolRuntime, session_id: str
) -> Completed | None:
    """Handler-level read-only guard (defense in depth behind runtime veto)."""
    if runtime.session_execution_mode(session_id) == ExecutionMode.PLAN.value:
        return Completed(PLAN_MODE_VETO_TEXT, is_error=True)
    return None


def plan_bash_gate(
    runtime: NikaToolRuntime,
    session_id: str,
    arguments: Mapping[str, Any],
) -> Completed | None:
    """Allow read-only bash or consume an exact one-shot grant before spawn."""
    command = str(arguments.get("command") or "")
    device = str(arguments.get("device") or "")
    detach = bool(arguments.get("detach", False))
    raw_cwd = str(arguments.get("cwd") or "")
    if classify_plan_bash(
        command, device=device, detach=detach, cwd=raw_cwd
    ).allow_readonly:
        return None
    req = build_plan_bash_request(runtime, session_id, arguments)
    if req is not None and runtime.consume_plan_bash_grant(session_id, req.key):
        PLAN_BASH_GRANT_USED.set(req.key)
        return None
    if req is not None:
        runtime.record_plan_bash_request(session_id, req)
    preview = command.strip().splitlines()[0][:120] if command.strip() else ""
    return Completed(
        f"[NEED_DECISION] Plan mode bash blocked (command: {preview}). "
        "If running this exact command once is required to finalize the "
        "plan, call report_task(status='need_decision', summary=...) to ask "
        "the owner; otherwise include it in submit_plan.",
        is_error=True,
    )


def plan_execution_veto(
    runtime: NikaToolRuntime,
    session_id: str,
    call: ToolCall,
    spec: ToolSpec,
    arguments: Mapping[str, Any],
    *,
    external: bool = False,
) -> Completed | None:
    """Default-deny Plan Mode veto evaluated live on every tool execution."""
    if runtime.session_execution_mode(session_id) != ExecutionMode.PLAN.value:
        return None
    if external:
        return Completed(
            f"[PLAN_MODE] External/MCP tool '{call.name}' is disabled in "
            "Plan Mode.",
            is_error=True,
        )
    name = call.name
    if name in PLAN_ALLOWED_ORCH:
        return None
    if name == "bash":
        return plan_bash_gate(runtime, session_id, arguments)
    if name in PLAN_HARD_DENY:
        return Completed(
            f"[PLAN_MODE] Tool '{name}' is disabled in Plan Mode (read-only).",
            is_error=True,
        )
    refined = runtime.refine_calls(
        (ValidatedCall(call=call, spec=spec, arguments=arguments),)
    )[0]
    if refined.spec.effect == ToolEffect.READ_ONLY:
        return None
    return Completed(
        f"[PLAN_MODE] Tool '{name}' (effect={refined.spec.effect.value}) is "
        "blocked in Plan Mode. Only read-only actions are allowed.",
        is_error=True,
    )


def register_plan_tools(runtime: NikaToolRuntime, ledger: NikaLedger) -> None:
    """Register the always-visible submit_plan tool onto the shared runtime."""
    if "submit_plan" in {spec.name for spec in runtime.catalog()}:
        return

    async def _submit_plan(
        args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        ident = runtime.get_identity(ctx.session_id)
        if ident is None:
            return Completed("Unbound session identity", is_error=True)
        if (
            runtime.session_execution_mode(ctx.session_id)
            != ExecutionMode.PLAN.value
        ):
            return Completed(
                "[PLAN_MODE] Plan Mode is not active for this thread; "
                "proceed normally or ask the user to enable Plan Mode.",
                is_error=True,
            )
        task = await ledger.get_task(ident.task_id)
        if task is None:
            return Completed("Task not found", is_error=True)
        if task.parent_task_id or task.kind != TaskKind.INGRESS:
            return Completed(
                "[PLAN_MODE] Dispatched sub-agents cannot submit a root "
                "plan for approval. Return your proposed plan to main via "
                "report_task(status='done', summary=<your plan>) so main "
                "can review it and call submit_plan.",
                is_error=True,
            )
        plan = str(args["plan"]).strip()
        title = str(args.get("title") or "").strip()
        if not plan:
            return Completed("plan must be non-empty", is_error=True)
        if ident.thread_key:
            runtime.bump_plan_epoch(ident.thread_key)
            runtime.revoke_plan_bash_grants(thread_key=ident.thread_key)
        body = f"# {title}\n\n{plan}" if title else plan
        await ledger.record_report(
            ident.task_id,
            ReportStatus.NEED_DECISION,
            summary=body,
            approval_scope=ApprovalScope.PLAN_EXECUTE,
        )
        return Completed(body, concludes_turn=True)

    runtime.register(
        SUBMIT_PLAN_SPEC,
        _submit_plan,
        roles=["main", "coder", "top_talent", "doc_research", "eval"],
    )
