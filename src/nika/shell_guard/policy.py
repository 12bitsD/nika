"""Command schemas and lexical policy for host bash validation."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

PROTECTED_LOWER = frozenset(
    {"agents.md", "claude.md", ".agents", "skills", "specialists", ".git"}
)
PROTECTED_ANYWHERE = frozenset({"agents.md", "claude.md", ".git"})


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
