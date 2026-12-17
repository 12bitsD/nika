"""Backend-enforced read-only Plan Mode (#17).

Two independent gates:
- Catalog filtering in scheduler._assemble_runtime_and_config (presentation).
- This guard hook, evaluated for EVERY tool call (incl. MCP/extension tools and
  dispatch/handoff children), so plan mode cannot be bypassed by refining
  statically READ_ONLY tools (session_ctl.rename/fork, pocket.todo.delete,
  schedule_ctl.create) or by shell metacharacters.
"""

from __future__ import annotations

import json
import logging
import posixpath
import re
import shlex
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolSpec,
    ValidatedCall,
    utc_now,
)
from nextloop import ToolCall as NextToolCall

from nika.core.tools import NikaToolRuntime, PreToolHook

if TYPE_CHECKING:
    from nika.storage.db import NikaLedger

logger = logging.getLogger(__name__)

PLAN_BLOCKED_TOOLS = frozenset({"write", "edit", "git_host_push"})

PLAN_ALLOWED_ORCHESTRATION = frozenset(
    {
        "submit_plan",
        "report_task",
        "consult_peer",
        "dispatch_task",
        "message_peer",
    }
)

_PLAN_DENY_MSG = (
    "计划模式为只读：工具 '{name}' 可能修改状态。请先 submit_plan 并等待批准。"
)

_READERS = frozenset(
    {"ls", "cat", "head", "tail", "wc", "pwd", "stat", "file", "du", "df"}
)
_GIT_SUBCOMMANDS = frozenset(
    {
        "status",
        "diff",
        "log",
        "show",
        "grep",
        "ls-files",
        "ls-tree",
        "rev-parse",
        "blame",
        "describe",
        "shortlog",
        "tag",
        "branch",
        "remote",
    }
)
_GIT_SUBCOMMAND_DENY = (
    "--no-index",
    "--ext-diff",
    "--textconv",
    "--attr-source",
    "--show-signature",
    "--contents",
)
_GIT_REF_LIST_ALLOW = frozenset(
    {
        "--list",
        "-l",
        "-a",
        "--all",
        "-r",
        "--remotes",
        "--show-current",
        "--contains",
        "--merged",
        "--no-merged",
        "-n",
        "-v",
        "--verbose",
        "--sort",
        "--format",
        "--no-color",
        "--color",
        "--column",
        "--no-column",
        "-q",
        "--quiet",
        "--ignore-case",
        "-i",
    }
)
_GIT_REF_DENY = (
    "-d",
    "-D",
    "-m",
    "-M",
    "-c",
    "-C",
    "-f",
    "-F",
    "-s",
    "-u",
    "--delete",
    "--move",
    "--copy",
    "--force",
    "--annotate",
    "--file",
    "--message",
    "--sign",
    "--local-user",
    "--set-upstream-to",
    "--unset-upstream",
    "--add",
    "--remove",
    "--edit-description",
)
_GIT_LONG_OPTIONS: dict[str, frozenset[str]] = {
    "status": frozenset(
        [
            "--...",
            "--ahead-behind",
            "--attr-source",
            "--branch",
            "--column",
            "--config-env",
            "--contents",
            "--exec",
            "--exec-path",
            "--ext-diff",
            "--find-renames",
            "--git-dir",
            "--html-path",
            "--ignore-submodules",
            "--ignored",
            "--info-path",
            "--long",
            "--man-path",
            "--no-ahead-behind",
            "--no-branch",
            "--no-column",
            "--no-ignore-submodules",
            "--no-ignored",
            "--no-index",
            "--no-long",
            "--no-null",
            "--no-porcelain",
            "--no-renames",
            "--no-short",
            "--no-show-stash",
            "--no-untracked-files",
            "--no-verbose",
            "--null",
            "--output",
            "--paginate",
            "--porcelain",
            "--receive-pack",
            "--renames",
            "--short",
            "--show-signature",
            "--show-stash",
            "--textconv",
            "--untracked-files",
            "--upload-pack",
            "--verbose",
            "--work-tree",
        ]
    ),
    "diff": frozenset(
        [
            "--abbrev",
            "--anchored",
            "--attr-source",
            "--base",
            "--binary",
            "--break-rewrites",
            "--cached",
            "--cc",
            "--check",
            "--color",
            "--color-moved",
            "--color-moved-ws",
            "--color-words",
            "--combined-all-paths",
            "--compact-summary",
            "--config-env",
            "--contents",
            "--cumulative",
            "--default-prefix",
            "--diff-algorithm",
            "--diff-filter",
            "--dirstat",
            "--dirstat-by-file",
            "--dst-prefix",
            "--exec",
            "--exec-path",
            "--exit-code",
            "--ext-diff",
            "--find-copies",
            "--find-copies-harder",
            "--find-object",
            "--find-renames",
            "--follow",
            "--full-index",
            "--function-context",
            "--git-dir",
            "--histogram",
            "--html-path",
            "--ignore-all-space",
            "--ignore-blank-lines",
            "--ignore-cr-at-eol",
            "--ignore-matching-lines",
            "--ignore-space-at-eol",
            "--ignore-space-change",
            "--ignore-submodules",
            "--indent-heuristic",
            "--index",
            "--info-path",
            "--inter-hunk-context",
            "--irreversible-delete",
            "--ita-invisible-in-index",
            "--ita-visible-in-index",
            "--line-prefix",
            "--man-path",
            "--merge-base",
            "--minimal",
            "--name-only",
            "--name-status",
            "--no-abbrev",
            "--no-color",
            "--no-color-moved",
            "--no-color-moved-ws",
            "--no-compact-summary",
            "--no-exit-code",
            "--no-ext-diff",
            "--no-find-copies-harder",
            "--no-follow",
            "--no-full-index",
            "--no-function-context",
            "--no-ignore-matching-lines",
            "--no-indent-heuristic",
            "--no-index",
            "--no-patch",
            "--no-prefix",
            "--no-quiet",
            "--no-relative",
            "--no-rename-empty",
            "--no-renames",
            "--no-stat",
            "--no-text",
            "--no-textconv",
            "--numstat",
            "--ours",
            "--output",
            "--output-indicator-context",
            "--output-indicator-new",
            "--output-indicator-old",
            "--paginate",
            "--patch",
            "--patch-with-raw",
            "--patch-with-stat",
            "--patience",
            "--pickaxe-all",
            "--pickaxe-regex",
            "--prefix",
            "--quiet",
            "--raw",
            "--receive-pack",
            "--relative",
            "--rename-empty",
            "--renames",
            "--rotate-to",
            "--shortstat",
            "--show-signature",
            "--skip-to",
            "--src-prefix",
            "--staged",
            "--stat",
            "--stat-count",
            "--stat-graph-width",
            "--stat-name-width",
            "--stat-width",
            "--submodule",
            "--summary",
            "--text",
            "--textconv",
            "--theirs",
            "--unified",
            "--upload-pack",
            "--word-diff",
            "--word-diff-regex",
            "--work-tree",
            "--ws-error-highlight",
        ]
    ),
    "log": frozenset(
        [
            "--abbrev",
            "--abbrev-commit",
            "--after",
            "--all",
            "--all-match",
            "--alternate-refs",
            "--ancestry-path",
            "--anchored",
            "--attr-source",
            "--author",
            "--author-date-order",
            "--basic-regexp",
            "--before",
            "--binary",
            "--bisect",
            "--boundary",
            "--branches",
            "--break-rewrites",
            "--cc",
            "--check",
            "--cherry-mark",
            "--cherry-pick",
            "--children",
            "--clear-decorations",
            "--color",
            "--color-moved",
            "--color-moved-ws",
            "--color-words",
            "--combined-all-paths",
            "--committer",
            "--compact-summary",
            "--config-env",
            "--contents",
            "--cumulative",
            "--date",
            "--date-order",
            "--dd",
            "--decorate",
            "--decorate-refs",
            "--decorate-refs-exclude",
            "--default-prefix",
            "--dense",
            "--diff-algorithm",
            "--diff-filter",
            "--diff-merges",
            "--dirstat",
            "--dirstat-by-file",
            "--do-walk",
            "--dst-prefix",
            "--encoding",
            "--exclude-first-parent-only",
            "--exclude-hidden",
            "--exec",
            "--exec-path",
            "--exit-code",
            "--expand-tabs",
            "--ext-diff",
            "--extended-regexp",
            "--find-copies",
            "--find-copies-harder",
            "--find-object",
            "--find-renames",
            "--first-parent",
            "--fixed-strings",
            "--follow",
            "--format",
            "--full-diff",
            "--full-history",
            "--full-index",
            "--function-context",
            "--git-dir",
            "--graph",
            "--grep",
            "--grep-reflog",
            "--histogram",
            "--html-path",
            "--ignore-all-space",
            "--ignore-blank-lines",
            "--ignore-cr-at-eol",
            "--ignore-matching-lines",
            "--ignore-missing",
            "--ignore-space-at-eol",
            "--ignore-space-change",
            "--ignore-submodules",
            "--indent-heuristic",
            "--info-path",
            "--inter-hunk-context",
            "--invert-grep",
            "--irreversible-delete",
            "--left-only",
            "--left-right",
            "--line-prefix",
            "--mailmap",
            "--man-path",
            "--max-age",
            "--max-count",
            "--max-parents",
            "--merges",
            "--min-age",
            "--min-parents",
            "--minimal",
            "--name-only",
            "--name-status",
            "--no-abbrev-commit",
            "--no-color",
            "--no-color-moved",
            "--no-color-moved-ws",
            "--no-decorate",
            "--no-decorate-refs",
            "--no-decorate-refs-exclude",
            "--no-diff-merges",
            "--no-expand-tabs",
            "--no-ext-diff",
            "--no-indent-heuristic",
            "--no-index",
            "--no-mailmap",
            "--no-max-parents",
            "--no-merges",
            "--no-min-parents",
            "--no-notes",
            "--no-patch",
            "--no-prefix",
            "--no-quiet",
            "--no-relative",
            "--no-renames",
            "--no-source",
            "--no-stat",
            "--no-textconv",
            "--no-use-mailmap",
            "--no-walk",
            "--not",
            "--notes",
            "--numstat",
            "--oneline",
            "--output",
            "--output-indicator-context",
            "--output-indicator-new",
            "--output-indicator-old",
            "--paginate",
            "--parents",
            "--patch",
            "--patch-with-raw",
            "--patch-with-stat",
            "--patience",
            "--perl-regexp",
            "--pickaxe-all",
            "--pickaxe-regex",
            "--prefix",
            "--pretty",
            "--quiet",
            "--raw",
            "--receive-pack",
            "--reflog",
            "--regexp-ignore-case",
            "--relative",
            "--relative-date",
            "--remerge-diff",
            "--remotes",
            "--remove-empty",
            "--renames",
            "--reverse",
            "--right-only",
            "--root",
            "--shortstat",
            "--show-linear-break",
            "--show-notes-by-default",
            "--show-pulls",
            "--show-signature",
            "--simplify-by-decoration",
            "--simplify-merges",
            "--since",
            "--since-as-filter",
            "--single-worktree",
            "--source",
            "--sparse",
            "--src-prefix",
            "--stat",
            "--submodule",
            "--summary",
            "--tags",
            "--text",
            "--textconv",
            "--topo-order",
            "--unified",
            "--until",
            "--upload-pack",
            "--use-mailmap",
            "--walk",
            "--walk-reflogs",
            "--word-diff",
            "--word-diff-regex",
            "--work-tree",
            "--ws-error-highlight",
        ]
    ),
    "show": frozenset(
        [
            "--abbrev",
            "--abbrev-commit",
            "--anchored",
            "--attr-source",
            "--binary",
            "--break-rewrites",
            "--cc",
            "--check",
            "--clear-decorations",
            "--color",
            "--color-moved",
            "--color-moved-ws",
            "--color-words",
            "--combined-all-paths",
            "--compact-summary",
            "--config-env",
            "--contents",
            "--cumulative",
            "--dd",
            "--decorate",
            "--decorate-refs",
            "--decorate-refs-exclude",
            "--default-prefix",
            "--diff-algorithm",
            "--diff-filter",
            "--diff-merges",
            "--dirstat",
            "--dirstat-by-file",
            "--dst-prefix",
            "--encoding",
            "--exec",
            "--exec-path",
            "--exit-code",
            "--expand-tabs",
            "--ext-diff",
            "--find-copies",
            "--find-copies-harder",
            "--find-object",
            "--find-renames",
            "--format",
            "--full-index",
            "--function-context",
            "--git-dir",
            "--histogram",
            "--html-path",
            "--ignore-all-space",
            "--ignore-blank-lines",
            "--ignore-cr-at-eol",
            "--ignore-matching-lines",
            "--ignore-space-at-eol",
            "--ignore-space-change",
            "--ignore-submodules",
            "--indent-heuristic",
            "--info-path",
            "--inter-hunk-context",
            "--irreversible-delete",
            "--line-prefix",
            "--mailmap",
            "--man-path",
            "--minimal",
            "--name-only",
            "--name-status",
            "--no-abbrev-commit",
            "--no-color",
            "--no-color-moved",
            "--no-color-moved-ws",
            "--no-decorate",
            "--no-decorate-refs",
            "--no-decorate-refs-exclude",
            "--no-diff-merges",
            "--no-expand-tabs",
            "--no-ext-diff",
            "--no-indent-heuristic",
            "--no-index",
            "--no-mailmap",
            "--no-patch",
            "--no-prefix",
            "--no-quiet",
            "--no-relative",
            "--no-renames",
            "--no-source",
            "--no-stat",
            "--no-textconv",
            "--no-use-mailmap",
            "--numstat",
            "--oneline",
            "--output",
            "--output-indicator-context",
            "--output-indicator-new",
            "--output-indicator-old",
            "--paginate",
            "--patch",
            "--patch-with-raw",
            "--patch-with-stat",
            "--patience",
            "--pickaxe-all",
            "--pickaxe-regex",
            "--prefix",
            "--pretty",
            "--quiet",
            "--raw",
            "--receive-pack",
            "--relative",
            "--remerge-diff",
            "--renames",
            "--shortstat",
            "--show-signature",
            "--source",
            "--src-prefix",
            "--stat",
            "--submodule",
            "--summary",
            "--text",
            "--textconv",
            "--unified",
            "--upload-pack",
            "--use-mailmap",
            "--word-diff",
            "--word-diff-regex",
            "--work-tree",
            "--ws-error-highlight",
        ]
    ),
    "grep": frozenset(
        [
            "--...",
            "--after-context",
            "--all-match",
            "--and",
            "--attr-source",
            "--basic-regexp",
            "--before-context",
            "--break",
            "--cached",
            "--color",
            "--column",
            "--config-env",
            "--contents",
            "--context",
            "--count",
            "--exclude-standard",
            "--exec",
            "--exec-path",
            "--ext-diff",
            "--extended-regexp",
            "--files-with-matches",
            "--files-without-match",
            "--fixed-strings",
            "--full-name",
            "--function-context",
            "--git-dir",
            "--heading",
            "--html-path",
            "--ignore-case",
            "--index",
            "--info-path",
            "--invert-match",
            "--line-number",
            "--man-path",
            "--max-count",
            "--max-depth",
            "--name-only",
            "--no-after-context",
            "--no-all-match",
            "--no-basic-regexp",
            "--no-before-context",
            "--no-break",
            "--no-cached",
            "--no-color",
            "--no-column",
            "--no-context",
            "--no-count",
            "--no-exclude-standard",
            "--no-extended-regexp",
            "--no-files-with-matches",
            "--no-files-without-match",
            "--no-fixed-strings",
            "--no-full-name",
            "--no-function-context",
            "--no-heading",
            "--no-ignore-case",
            "--no-index",
            "--no-invert-match",
            "--no-line-number",
            "--no-max-count",
            "--no-name-only",
            "--no-only-matching",
            "--no-perl-regexp",
            "--no-quiet",
            "--no-recurse-submodules",
            "--no-recursive",
            "--no-show-function",
            "--no-text",
            "--no-textconv",
            "--no-threads",
            "--no-untracked",
            "--no-word-regexp",
            "--not",
            "--only-matching",
            "--or",
            "--output",
            "--paginate",
            "--perl-regexp",
            "--quiet",
            "--receive-pack",
            "--recurse-submodules",
            "--recursive",
            "--show-function",
            "--show-signature",
            "--text",
            "--textconv",
            "--threads",
            "--untracked",
            "--upload-pack",
            "--word-regexp",
            "--work-tree",
        ]
    ),
    "ls-files": frozenset(
        [
            "--...",
            "--abbrev",
            "--attr-source",
            "--cached",
            "--config-env",
            "--contents",
            "--debug",
            "--deduplicate",
            "--deleted",
            "--directory",
            "--empty-directory",
            "--eol",
            "--error-unmatch",
            "--exclude",
            "--exclude-from",
            "--exclude-per-directory",
            "--exclude-standard",
            "--exec",
            "--exec-path",
            "--ext-diff",
            "--format",
            "--full-name",
            "--git-dir",
            "--html-path",
            "--ignored",
            "--info-path",
            "--killed",
            "--man-path",
            "--modified",
            "--no-abbrev",
            "--no-cached",
            "--no-debug",
            "--no-deduplicate",
            "--no-deleted",
            "--no-directory",
            "--no-empty-directory",
            "--no-eol",
            "--no-error-unmatch",
            "--no-exclude-per-directory",
            "--no-ignored",
            "--no-index",
            "--no-killed",
            "--no-modified",
            "--no-others",
            "--no-recurse-submodules",
            "--no-resolve-undo",
            "--no-sparse",
            "--no-stage",
            "--no-unmerged",
            "--no-with-tree",
            "--others",
            "--output",
            "--paginate",
            "--receive-pack",
            "--recurse-submodules",
            "--resolve-undo",
            "--show-signature",
            "--sparse",
            "--stage",
            "--textconv",
            "--unmerged",
            "--upload-pack",
            "--with-tree",
            "--work-tree",
        ]
    ),
    "ls-tree": frozenset(
        [
            "--...",
            "--abbrev",
            "--attr-source",
            "--config-env",
            "--contents",
            "--exec",
            "--exec-path",
            "--ext-diff",
            "--format",
            "--full-name",
            "--full-tree",
            "--git-dir",
            "--html-path",
            "--info-path",
            "--long",
            "--man-path",
            "--name-only",
            "--name-status",
            "--no-abbrev",
            "--no-full-name",
            "--no-full-tree",
            "--no-index",
            "--object-only",
            "--output",
            "--paginate",
            "--receive-pack",
            "--show-signature",
            "--textconv",
            "--upload-pack",
            "--work-tree",
        ]
    ),
    "rev-parse": frozenset(
        [
            "--abbrev-ref",
            "--absolute-git-dir",
            "--all",
            "--attr-source",
            "--branches",
            "--config-env",
            "--contents",
            "--default",
            "--disambiguate",
            "--exclude",
            "--exec",
            "--exec-path",
            "--ext-diff",
            "--flags",
            "--git-common-dir",
            "--git-completion-helper",
            "--git-dir",
            "--git-path",
            "--glob",
            "--html-path",
            "--info-path",
            "--is-bare-repository",
            "--is-inside-git-dir",
            "--is-inside-work-tree",
            "--is-shallow-repository",
            "--local-env-vars",
            "--man-path",
            "--max-count",
            "--max-parents",
            "--min-parents",
            "--no-flags",
            "--no-index",
            "--no-max-parents",
            "--no-min-parents",
            "--no-revs",
            "--not",
            "--output",
            "--paginate",
            "--parseopt",
            "--prefix",
            "--receive-pack",
            "--remotes",
            "--resolve-git-dir",
            "--revs-only",
            "--shared-index-path",
            "--short",
            "--show-cdup",
            "--show-object-format",
            "--show-prefix",
            "--show-signature",
            "--show-superproject-working-tree",
            "--show-toplevel",
            "--since",
            "--sq",
            "--sq-quote",
            "--symbolic",
            "--symbolic-full-name",
            "--tags",
            "--textconv",
            "--until",
            "--upload-pack",
            "--verify",
            "--work-tree",
        ]
    ),
    "blame": frozenset(
        [
            "--...",
            "--abbrev",
            "--attr-source",
            "--color-by-age",
            "--color-lines",
            "--config-env",
            "--contents",
            "--exec",
            "--exec-path",
            "--ext-diff",
            "--git-dir",
            "--html-path",
            "--ignore-rev",
            "--ignore-revs-file",
            "--incremental",
            "--info-path",
            "--line-porcelain",
            "--man-path",
            "--minimal",
            "--no-abbrev",
            "--no-color-by-age",
            "--no-color-lines",
            "--no-contents",
            "--no-ignore-rev",
            "--no-ignore-revs-file",
            "--no-incremental",
            "--no-index",
            "--no-line-porcelain",
            "--no-minimal",
            "--no-porcelain",
            "--no-progress",
            "--no-root",
            "--no-score-debug",
            "--no-show-email",
            "--no-show-name",
            "--no-show-number",
            "--no-show-stats",
            "--output",
            "--paginate",
            "--porcelain",
            "--progress",
            "--receive-pack",
            "--root",
            "--score-debug",
            "--show-email",
            "--show-name",
            "--show-number",
            "--show-signature",
            "--show-stats",
            "--textconv",
            "--upload-pack",
            "--work-tree",
        ]
    ),
    "describe": frozenset(
        [
            "--...",
            "--abbrev",
            "--all",
            "--always",
            "--attr-source",
            "--broken",
            "--candidates",
            "--config-env",
            "--contains",
            "--contents",
            "--debug",
            "--dirty",
            "--exact-match",
            "--exclude",
            "--exec",
            "--exec-path",
            "--ext-diff",
            "--first-parent",
            "--git-dir",
            "--html-path",
            "--info-path",
            "--long",
            "--man-path",
            "--match",
            "--no-abbrev",
            "--no-all",
            "--no-always",
            "--no-broken",
            "--no-candidates",
            "--no-contains",
            "--no-debug",
            "--no-dirty",
            "--no-exact-match",
            "--no-exclude",
            "--no-first-parent",
            "--no-index",
            "--no-long",
            "--no-match",
            "--no-tags",
            "--output",
            "--paginate",
            "--receive-pack",
            "--show-signature",
            "--tags",
            "--textconv",
            "--upload-pack",
            "--work-tree",
        ]
    ),
    "shortlog": frozenset(
        [
            "--after",
            "--all",
            "--all-match",
            "--alternate-refs",
            "--ancestry-path",
            "--attr-source",
            "--author",
            "--author-date-order",
            "--basic-regexp",
            "--before",
            "--bisect",
            "--boundary",
            "--branches",
            "--committer",
            "--config-env",
            "--contents",
            "--email",
            "--exclude-first-parent-only",
            "--exclude-hidden",
            "--exec",
            "--exec-path",
            "--ext-diff",
            "--extended-regexp",
            "--first-parent",
            "--fixed-strings",
            "--git-dir",
            "--grep",
            "--grep-reflog",
            "--group",
            "--html-path",
            "--ignore-missing",
            "--info-path",
            "--invert-grep",
            "--left-only",
            "--man-path",
            "--max-age",
            "--max-count",
            "--max-parents",
            "--merges",
            "--min-age",
            "--min-parents",
            "--no-committer",
            "--no-email",
            "--no-group",
            "--no-index",
            "--no-max-parents",
            "--no-merges",
            "--no-min-parents",
            "--no-numbered",
            "--no-summary",
            "--not",
            "--numbered",
            "--output",
            "--paginate",
            "--perl-regexp",
            "--pretty",
            "--receive-pack",
            "--reflog",
            "--regexp-ignore-case",
            "--remotes",
            "--remove-empty",
            "--right-only",
            "--show-linear-break",
            "--show-notes-by-default",
            "--show-pulls",
            "--show-signature",
            "--since",
            "--since-as-filter",
            "--single-worktree",
            "--summary",
            "--tags",
            "--textconv",
            "--until",
            "--upload-pack",
            "--work-tree",
        ]
    ),
    "tag": frozenset(
        [
            "--...",
            "--annotate",
            "--attr-source",
            "--cleanup",
            "--color",
            "--column",
            "--config-env",
            "--contains",
            "--contents",
            "--create-reflog",
            "--delete",
            "--edit",
            "--exec",
            "--exec-path",
            "--ext-diff",
            "--file",
            "--force",
            "--format",
            "--git-dir",
            "--html-path",
            "--ignore-case",
            "--info-path",
            "--list",
            "--local-user",
            "--man-path",
            "--merged",
            "--message",
            "--no-annotate",
            "--no-cleanup",
            "--no-color",
            "--no-column",
            "--no-contains",
            "--no-create-reflog",
            "--no-edit",
            "--no-file",
            "--no-force",
            "--no-format",
            "--no-ignore-case",
            "--no-index",
            "--no-local-user",
            "--no-merged",
            "--no-omit-empty",
            "--no-points-at",
            "--no-sign",
            "--no-sort",
            "--omit-empty",
            "--output",
            "--paginate",
            "--points-at",
            "--receive-pack",
            "--show-signature",
            "--sign",
            "--sort",
            "--textconv",
            "--trailer",
            "--upload-pack",
            "--verify",
            "--work-tree",
        ]
    ),
    "branch": frozenset(
        [
            "--...",
            "--abbrev",
            "--all",
            "--attr-source",
            "--color",
            "--column",
            "--config-env",
            "--contains",
            "--contents",
            "--copy",
            "--create-reflog",
            "--delete",
            "--edit-description",
            "--exec",
            "--exec-path",
            "--ext-diff",
            "--format",
            "--git-dir",
            "--html-path",
            "--ignore-case",
            "--info-path",
            "--list",
            "--man-path",
            "--merged",
            "--move",
            "--no-abbrev",
            "--no-color",
            "--no-column",
            "--no-contains",
            "--no-copy",
            "--no-create-reflog",
            "--no-delete",
            "--no-edit-description",
            "--no-format",
            "--no-ignore-case",
            "--no-index",
            "--no-list",
            "--no-merged",
            "--no-move",
            "--no-omit-empty",
            "--no-points-at",
            "--no-quiet",
            "--no-recurse-submodules",
            "--no-set-upstream-to",
            "--no-show-current",
            "--no-sort",
            "--no-track",
            "--no-unset-upstream",
            "--no-verbose",
            "--omit-empty",
            "--output",
            "--paginate",
            "--points-at",
            "--quiet",
            "--receive-pack",
            "--recurse-submodules",
            "--remotes",
            "--set-upstream-to",
            "--show-current",
            "--show-signature",
            "--sort",
            "--textconv",
            "--track",
            "--unset-upstream",
            "--upload-pack",
            "--verbose",
            "--work-tree",
        ]
    ),
    "remote": frozenset(
        [
            "--add",
            "--all",
            "--attr-source",
            "--auto",
            "--config-env",
            "--contents",
            "--delete",
            "--dry-run",
            "--exec",
            "--exec-path",
            "--ext-diff",
            "--git-dir",
            "--html-path",
            "--info-path",
            "--man-path",
            "--mirror",
            "--no-index",
            "--no-tags",
            "--no-verbose",
            "--output",
            "--paginate",
            "--prune",
            "--push",
            "--receive-pack",
            "--show-signature",
            "--tags",
            "--textconv",
            "--upload-pack",
            "--verbose",
            "--work-tree",
        ]
    ),
}
_GIT_TEXT_DENY = (
    "--output",
    "-o",
    "-O",
    "--ext-diff",
    "--textconv",
    "--no-index",
)
_GIT_DANGEROUS_LONG = frozenset(
    {
        "--no-index",
        "--output",
        "--ext-diff",
        "--textconv",
        "--attr-source",
        "--show-signature",
        "--contents",
        "--upload-pack",
        "--receive-pack",
        "--exec",
    }
)
_FIND_DENY = (
    "-H",
    "-L",
    "-follow",
    "-delete",
    "-exec",
    "-execdir",
    "-ok",
    "-okdir",
    "-fprint",
    "-fprint0",
    "-fprintf",
    "-fls",
)
# GNU findutils accepts unambiguous single-dash predicate prefixes
# (`-del` -> `-delete`, `-fol` -> `-follow`). Normalize against the full
# predicate table and fail closed on unknown or ambiguous tokens.
_FIND_KNOWN = (
    "-H",
    "-L",
    "-P",
    "-D",
    "-O",
    "--help",
    "--version",
    "-help",
    "-version",
    "-maxdepth",
    "-mindepth",
    "-depth",
    "-d",
    "-daystart",
    "-follow",
    "-ignore_readdir_race",
    "-noignore_readdir_race",
    "-mount",
    "-xdev",
    "-noleaf",
    "-regextype",
    "-warn",
    "-nowarn",
    "-xautofs",
    "-amin",
    "-anewer",
    "-atime",
    "-cmin",
    "-cnewer",
    "-ctime",
    "-empty",
    "-executable",
    "-false",
    "-fstype",
    "-gid",
    "-group",
    "-ilname",
    "-iname",
    "-inum",
    "-ipath",
    "-iregex",
    "-iwholename",
    "-links",
    "-lname",
    "-mmin",
    "-mtime",
    "-name",
    "-newer",
    "-nogroup",
    "-nouser",
    "-path",
    "-perm",
    "-readable",
    "-regex",
    "-samefile",
    "-size",
    "-true",
    "-type",
    "-uid",
    "-used",
    "-user",
    "-wholename",
    "-writable",
    "-xtype",
    "-context",
    "-delete",
    "-exec",
    "-execdir",
    "-fls",
    "-fprint",
    "-fprint0",
    "-fprintf",
    "-ls",
    "-ok",
    "-okdir",
    "-print",
    "-print0",
    "-printf",
    "-prune",
    "-quit",
    "-a",
    "-and",
    "-o",
    "-or",
    "-not",
)
_FIND_ARG_PREDICATES = frozenset(
    {
        "-D",
        "-O",
        "-maxdepth",
        "-mindepth",
        "-regextype",
        "-amin",
        "-atime",
        "-cmin",
        "-ctime",
        "-fstype",
        "-gid",
        "-group",
        "-ilname",
        "-iname",
        "-inum",
        "-ipath",
        "-iregex",
        "-iwholename",
        "-links",
        "-lname",
        "-mmin",
        "-mtime",
        "-name",
        "-path",
        "-perm",
        "-regex",
        "-size",
        "-type",
        "-uid",
        "-used",
        "-user",
        "-wholename",
        "-xtype",
        "-context",
        "-printf",
    }
)
_FIND_FILE_PREDICATES = frozenset({"-anewer", "-cnewer", "-newer", "-samefile"})
_FIND_NEWER_XY_RE = re.compile(r"^-newer[aBcmt]{2}$")
_SYMLINK_FOLLOW_DENY: dict[str, tuple[str, ...]] = {
    "rg": ("-L", "--follow"),
    "grep": ("-R", "--dereference-recursive"),
    "ls": (
        "-L",
        "-H",
        "--dereference",
        "--dereference-command-line",
        "--dereference-command-line-symlink-to-dir",
    ),
    "du": ("-L", "-H", "-D", "--dereference", "--dereference-args"),
    "stat": ("-L", "--dereference"),
    "file": ("-L", "--dereference"),
}
# Complete GNU getopt_long option tables: unambiguous abbreviations are
# canonicalized before deny/value checks; unknown/ambiguous ones fail closed.
_GNU_LONG_OPTIONS: dict[str, tuple[str, ...]] = {
    "cat": (
        "--help",
        "--number",
        "--number-nonblank",
        "--show-all",
        "--show-ends",
        "--show-nonprinting",
        "--show-tabs",
        "--squeeze-blank",
        "--version",
    ),
    "df": (
        "--all",
        "--block-size",
        "--exclude-type",
        "--help",
        "--human-readable",
        "--inodes",
        "--local",
        "--no-sync",
        "--output",
        "--portability",
        "--print-type",
        "--si",
        "--sync",
        "--total",
        "--type",
        "--version",
    ),
    "du": (
        "--all",
        "--apparent-size",
        "--block-size",
        "--bytes",
        "--count-links",
        "--dereference",
        "--dereference-args",
        "--exclude",
        "--exclude-from",
        "--files0-from",
        "--help",
        "--human-readable",
        "--inodes",
        "--max-depth",
        "--no-dereference",
        "--null",
        "--one-file-system",
        "--separate-dirs",
        "--si",
        "--summarize",
        "--threshold",
        "--time",
        "--time-style",
        "--total",
        "--version",
    ),
    "file": (
        "--apple",
        "--brief",
        "--checking-printout",
        "--compile",
        "--debug",
        "--dereference",
        "--exclude",
        "--exclude-quiet",
        "--extension",
        "--files-from",
        "--help",
        "--keep-going",
        "--list",
        "--load",
        "--magic-file",
        "--mime",
        "--mime-encoding",
        "--mime-type",
        "--no-buffer",
        "--no-dereference",
        "--no-pad",
        "--parameter",
        "--preserve-date",
        "--print0",
        "--raw",
        "--separator",
        "--special-files",
        "--uncompress",
        "--uncompress-noreport",
        "--version",
    ),
    "grep": (
        "--after-context",
        "--basic-regexp",
        "--before-context",
        "--binary",
        "--binary-files",
        "--byte-offset",
        "--color",
        "--colour",
        "--context",
        "--count",
        "--dereference-recursive",
        "--devices",
        "--directories",
        "--exclude",
        "--exclude-dir",
        "--exclude-from",
        "--extended-regexp",
        "--file",
        "--files-with-matches",
        "--files-without-match",
        "--fixed-strings",
        "--group-separator",
        "--help",
        "--ignore-case",
        "--include",
        "--initial-tab",
        "--invert-match",
        "--label",
        "--line-buffered",
        "--line-number",
        "--line-regexp",
        "--max-count",
        "--mmap",
        "--no-filename",
        "--no-group-separator",
        "--no-ignore-case",
        "--no-messages",
        "--null",
        "--null-data",
        "--only-matching",
        "--perl-regexp",
        "--quiet",
        "--recursive",
        "--regexp",
        "--silent",
        "--text",
        "--version",
        "--with-filename",
        "--word-regexp",
    ),
    "head": (
        "--bytes",
        "--help",
        "--lines",
        "--quiet",
        "--silent",
        "--verbose",
        "--version",
        "--zero-terminated",
    ),
    "ls": (
        "--all",
        "--almost-all",
        "--author",
        "--block-size",
        "--classify",
        "--color",
        "--context",
        "--dereference",
        "--dereference-command-line",
        "--dereference-command-line-symlink-to-dir",
        "--directory",
        "--dired",
        "--escape",
        "--file-type",
        "--format",
        "--full-time",
        "--group-directories-first",
        "--help",
        "--hide",
        "--hide-control-chars",
        "--human-readable",
        "--hyperlink",
        "--ignore",
        "--ignore-backups",
        "--indicator-style",
        "--inode",
        "--kibibytes",
        "--literal",
        "--no-group",
        "--numeric-uid-gid",
        "--quote-name",
        "--quoting-style",
        "--recursive",
        "--reverse",
        "--show-control-chars",
        "--si",
        "--size",
        "--sort",
        "--tabsize",
        "--time",
        "--time-style",
        "--version",
        "--width",
        "--zero",
    ),
    "pwd": ("--help", "--logical", "--physical", "--version"),
    "stat": (
        "--cached",
        "--dereference",
        "--file-system",
        "--format",
        "--help",
        "--printf",
        "--terse",
        "--version",
    ),
    "tail": (
        "--bytes",
        "--follow",
        "--help",
        "--lines",
        "--max-unchanged-stats",
        "--pid",
        "--quiet",
        "--retry",
        "--silent",
        "--sleep-interval",
        "--verbose",
        "--version",
        "--zero-terminated",
    ),
    "wc": (
        "--bytes",
        "--chars",
        "--files0-from",
        "--help",
        "--lines",
        "--max-line-length",
        "--total",
        "--version",
        "--words",
    ),
}
_JQ_DENY = (
    "-f",
    "--from-file",
    "--rawfile",
    "--slurpfile",
    "--argfile",
    "--run-tests",
)
_RG_DENY_PREFIX = ("--pre", "--pre-glob", "--hostname-bin")


def _scan_shell(command: str) -> tuple[bool, bool]:
    """Return (has_operator, has_expansion) with POSIX quote-state tracking.

    Single quotes are literal; double quotes neutralize | & ; < > but still
    allow backticks and $(...) / ${...} expansion, so those are rejected too.
    """
    single = False
    double = False
    escaped = False
    i = 0
    while i < len(command):
        ch = command[i]
        if escaped:
            if not single and ch == "$":
                return True, True
            escaped = False
            i += 1
            continue
        if ch == "\\" and not single:
            escaped = True
            i += 1
            continue
        if ch == "'" and not double:
            single = not single
            i += 1
            continue
        if ch == '"' and not single:
            double = not double
            i += 1
            continue
        if not single and not double:
            if ch in ("|", "&", ";", "<", ">", "\n", "\r"):
                return True, True
        if not single and ch == "`":
            return True, True
        if not single and ch in ("$", "{", "}"):
            return True, True
        i += 1
    if single or double:
        return True, True
    return False, False


def _deny(command: str) -> tuple[bool, str]:
    return False, (
        "计划模式为只读：命令 '"
        + command.strip()[:120]
        + "' 可能修改状态。请使用只读命令（如 rg/git status/git diff），"
        "或将该命令写入 submit_plan 的验证步骤，待批准后再执行。"
    )


def _basename(argv0: str) -> str:
    return argv0.rsplit("/", 1)[-1]


def _has_prefix(args: list[str], prefixes: tuple[str, ...]) -> bool:
    return any(
        arg == prefix or arg.startswith(prefix + "=")
        for arg in args
        for prefix in prefixes
    )


def _normalize_find_token(tok: str) -> str | None:
    if not tok.startswith("-") or tok == "-":
        return tok
    if _FIND_NEWER_XY_RE.fullmatch(tok) or re.fullmatch(r"-O[0-9]+", tok):
        return tok
    if tok in _FIND_KNOWN:
        return tok
    if tok.startswith("--"):
        return None
    matches = [opt for opt in _FIND_KNOWN if opt.startswith(tok)]
    return matches[0] if len(matches) == 1 else None


def _split_find_args(
    args: Sequence[str],
) -> tuple[list[str], list[str], list[str]] | None:
    """Split GNU find into (leading_opts, roots, normalized_expr)."""
    idx = 0
    leading: list[str] = []
    while idx < len(args):
        tok = args[idx]
        if tok in ("-H", "-L", "-P"):
            leading.append(tok)
            idx += 1
        elif tok in ("-D", "-O") and idx + 1 < len(args):
            leading.extend((tok, args[idx + 1]))
            idx += 2
        elif re.fullmatch(r"-O[0-9]+", tok) or re.fullmatch(r"-D[a-z,]+", tok):
            leading.append(tok)
            idx += 1
        else:
            break
    roots: list[str] = []
    while idx < len(args) and not args[idx].startswith(("-", "(", "!")):
        roots.append(args[idx])
        idx += 1
    expr: list[str] = []
    for tok in args[idx:]:
        norm = _normalize_find_token(tok)
        if norm is None:
            return None
        expr.append(norm)
    return leading, roots, expr


def _normalize_long_options(name: str, args: Sequence[str]) -> list[str] | None:
    known = _GNU_LONG_OPTIONS.get(name)
    if known is None:
        return list(args)
    out: list[str] = []
    after_ddash = False
    for arg in args:
        if after_ddash or not arg.startswith("--") or arg == "--":
            out.append(arg)
            if arg == "--":
                after_ddash = True
            continue
        flag, eq, val = arg.partition("=")
        if flag in known:
            out.append(arg)
            continue
        matches = [opt for opt in known if opt.startswith(flag)]
        if len(matches) != 1:
            return None
        out.append(matches[0] + eq + val)
    return out


def _split_git_subcommand(rest: list[str]) -> tuple[str, list[str]]:
    """Return (subcommand, args_after_subcommand), skipping global flags."""
    i = 0
    while i < len(rest):
        arg = rest[i]
        if not arg.startswith("-"):
            return arg, rest[i + 1 :]
        if arg in (
            "--color",
            "--no-color",
            "--no-pager",
            "--no-optional-locks",
        ):
            i += 1
            continue
        return "", []
    return "", []


def _git_remote_readonly(sub_args: list[str]) -> bool:
    if not sub_args:
        return True
    if sub_args in (["-v"], ["--verbose"]):
        return True
    # `git remote show <name>` queries the network and runs core.sshCommand.
    return bool(
        len(sub_args) == 2
        and sub_args[0] == "get-url"
        and not sub_args[1].startswith("-")
    )


def _normalize_git_long_opts(
    sub: str,
    sub_args: list[str],
    deny: frozenset[str] = frozenset(),
) -> list[str] | None:
    """Fail-closed unique-prefix normalization for git --long options.

    Git accepts unambiguous long-option prefixes (e.g. --no-ind for
    --no-index). Normalize every --flag before `--` against the subcommand's
    full option table so dangerous options cannot hide behind abbreviations.
    """
    known = _GIT_LONG_OPTIONS.get(sub, _GIT_DANGEROUS_LONG)
    denied = _GIT_DANGEROUS_LONG | deny
    out: list[str] = []
    after_sep = False
    for tok in sub_args:
        if after_sep or tok == "--" or not tok.startswith("--"):
            if tok == "--":
                after_sep = True
            out.append(tok)
            continue
        head, eq, val = tok.partition("=")
        if head in known and head not in denied:
            out.append(tok)
            continue
        matches = [opt for opt in known if opt.startswith(head)]
        if any(opt in denied for opt in matches) or len(matches) != 1:
            return None
        out.append(matches[0] + eq + val)
    return out


def _is_safe_ref_pattern(arg: str) -> bool:
    return bool(
        arg
        and not arg.startswith("-")
        and ".." not in arg
        and "@{" not in arg
        and "\\" not in arg
        and all(ord(c) >= 32 and ord(c) != 127 for c in arg)
    )


def _git_ref_readonly(sub: str, sub_args: list[str]) -> bool:
    normalized = _normalize_git_long_opts(
        sub, sub_args, frozenset(_GIT_REF_DENY)
    )
    if normalized is None:
        return False
    sub_args = normalized
    if _has_prefix(sub_args, _GIT_REF_DENY):
        return False
    if sub == "tag" and _has_prefix(sub_args, ("-a", "--annotate")):
        return False
    value_flags = {
        "--sort",
        "--format",
        "--contains",
        "--merged",
        "--no-merged",
        "-n",
    }
    has_list = False
    after_sep = False
    i = 0
    while i < len(sub_args):
        arg = sub_args[i]
        if arg == "--" and not after_sep:
            after_sep = True
            i += 1
            continue
        if after_sep or not arg.startswith("-"):
            if not has_list or not _is_safe_ref_pattern(arg):
                return False
            i += 1
            continue
        if arg.startswith("-l") and len(arg) > 2:
            has_list = True
            if not _is_safe_ref_pattern(arg[2:]):
                return False
            i += 1
            continue
        if (
            arg.startswith("-")
            and not arg.startswith("--")
            and len(arg) > 2
            and all(c in "larviqn" for c in arg[1:])
        ):
            if "l" in arg[1:]:
                has_list = True
            i += 1
            continue
        base = arg.split("=", 1)[0]
        if base not in _GIT_REF_LIST_ALLOW:
            return False
        if base in ("-l", "--list"):
            has_list = True
        if base in value_flags and "=" not in arg:
            if base in (
                "--contains",
                "--merged",
                "--no-merged",
            ) and i + 1 < len(sub_args):
                i += 2
                continue
            if base in ("--sort", "--format"):
                if i + 1 >= len(sub_args):
                    return False
                i += 2
                continue
        i += 1
    return True


def _git_readonly(args: list[str]) -> bool:
    sub, sub_args = _split_git_subcommand(args[1:])
    if sub not in _GIT_SUBCOMMANDS:
        return False
    extra_deny = (
        frozenset(_GIT_TEXT_DENY)
        if sub in ("diff", "log", "show")
        else frozenset()
    )
    normalized = _normalize_git_long_opts(sub, sub_args, extra_deny)
    if normalized is None:
        return False
    sub_args = normalized
    if _has_prefix(sub_args, _GIT_SUBCOMMAND_DENY):
        return False
    if sub == "remote":
        return _git_remote_readonly(sub_args)
    if sub in ("branch", "tag"):
        return _git_ref_readonly(sub, sub_args)
    return not (
        sub in ("diff", "log", "show") and _has_prefix(sub_args, _GIT_TEXT_DENY)
    )


_SHORT_VALUE_FLAGS: dict[str, frozenset[str]] = {
    "head": frozenset("nc"),
    "tail": frozenset("nc"),
    "file": frozenset("mfeP"),
    "du": frozenset("BtXd"),
    "df": frozenset("Btx"),
    "stat": frozenset("c"),
    "wc": frozenset(),
    "jq": frozenset("fL"),
    "rg": frozenset("efmABCgtTjM"),
    "grep": frozenset("efmABCD"),
}

_LONG_VALUE_FLAGS: dict[str, frozenset[str]] = {
    "head": frozenset({"--lines", "--bytes"}),
    "tail": frozenset(
        {
            "--lines",
            "--bytes",
            "--sleep-interval",
            "--pid",
            "--max-unchanged-stats",
        }
    ),
    "file": frozenset(
        {"--magic-file", "--files-from", "--exclude", "--parameter"}
    ),
    "du": frozenset(
        {
            "--block-size",
            "--threshold",
            "--exclude",
            "--exclude-from",
            "--files0-from",
            "--max-depth",
            "--time-style",
        }
    ),
    "df": frozenset({"--block-size", "--type", "--exclude-type", "--output"}),
    "stat": frozenset({"--format", "--printf"}),
    "wc": frozenset({"--files0-from"}),
    "jq": frozenset(
        {
            "--arg",
            "--argjson",
            "--slurpfile",
            "--rawfile",
            "--argfile",
            "--from-file",
            "--indent",
        }
    ),
    "rg": frozenset(
        {
            "--regexp",
            "--file",
            "--max-count",
            "--after-context",
            "--before-context",
            "--context",
            "--glob",
            "--iglob",
            "--type",
            "--type-not",
            "--type-add",
            "--color",
            "--colors",
            "--encoding",
            "--engine",
            "--field-context-separator",
            "--field-match-separator",
            "--max-columns",
            "--max-depth",
            "--path-separator",
            "--replace",
            "--sort",
            "--sortr",
            "--threads",
            "--hostname-bin",
            "--pre",
            "--pre-glob",
        }
    ),
    "grep": frozenset(
        {
            "--regexp",
            "--file",
            "--max-count",
            "--after-context",
            "--before-context",
            "--context",
            "--include",
            "--exclude",
            "--exclude-dir",
            "--exclude-from",
            "--color",
            "--colour",
            "--label",
            "--binary-files",
            "--directories",
            "--devices",
            "--line-buffered",
            "--group-separator",
        }
    ),
}

_SENSITIVE_PARTS = frozenset(
    {
        ".ssh",
        ".aws",
        ".gnupg",
        ".netrc",
        ".git-credentials",
        ".env",
        "secrets.env",
        "id_rsa",
        "id_ed25519",
    }
)
_SYSTEM_READ_DENY = ("/etc", "/proc", "/sys", "/var", "/boot", "/run")


def _expand_short_flags(
    args: Sequence[str], value_flags: frozenset[str]
) -> list[str]:
    """Split POSIX short-option clusters (`-fq` -> `-f`, `-q`) fail-closed."""
    out: list[str] = []
    after_ddash = False
    for arg in args:
        if (
            after_ddash
            or not arg.startswith("-")
            or arg.startswith("--")
            or len(arg) <= 2
        ):
            out.append(arg)
            if arg == "--":
                after_ddash = True
            continue
        chars = arg[1:]
        for idx, ch in enumerate(chars):
            out.append("-" + ch)
            if ch in value_flags:
                if idx + 1 < len(chars):
                    out.append(chars[idx + 1 :])
                break
    return out


_FILE_VALUE_LONG_FLAGS: dict[str, frozenset[str]] = {
    "rg": frozenset({"--file"}),
    "grep": frozenset({"--file", "--exclude-from"}),
    "file": frozenset({"--magic-file", "--files-from"}),
    "du": frozenset({"--files0-from", "--exclude-from"}),
    "wc": frozenset({"--files0-from"}),
}
_FILE_VALUE_SHORT_FLAGS: dict[str, frozenset[str]] = {
    "rg": frozenset("f"),
    "grep": frozenset("f"),
    "file": frozenset("mf"),
    "du": frozenset("X"),
}


def readonly_path_operands(argv: Sequence[str]) -> list[str]:
    """Extract file/directory path operands from a classified read-only argv."""
    if not argv:
        return []
    name = _basename(argv[0])
    rest = list(argv[1:])
    if name in ("git", "pwd"):
        return []
    if name == "find":
        parts = _split_find_args(rest)
        if parts is None:
            return ["/"]
        _, roots, expr = parts
        idx = 0
        while idx < len(expr):
            tok = expr[idx]
            if idx + 1 < len(expr):
                if tok in _FIND_FILE_PREDICATES or (
                    _FIND_NEWER_XY_RE.fullmatch(tok) and not tok.endswith("t")
                ):
                    roots.append(expr[idx + 1])
                    idx += 2
                    continue
                if tok in _FIND_ARG_PREDICATES or _FIND_NEWER_XY_RE.fullmatch(
                    tok
                ):
                    idx += 2
                    continue
            idx += 1
        return roots
    norm_rest = _normalize_long_options(name, rest)
    if norm_rest is None:
        return ["/"]
    rest = norm_rest
    short_vals = _SHORT_VALUE_FLAGS.get(name, frozenset())
    long_vals = _LONG_VALUE_FLAGS.get(name, frozenset())
    file_long = _FILE_VALUE_LONG_FLAGS.get(name, frozenset())
    file_short = _FILE_VALUE_SHORT_FLAGS.get(name, frozenset())
    paths: list[str] = []
    skip_first = name in ("rg", "grep", "jq")
    first_supplied = False
    after_ddash = False
    i = 0
    while i < len(rest):
        tok = rest[i]
        if after_ddash:
            if skip_first and not first_supplied:
                first_supplied = True
            else:
                paths.append(tok)
            i += 1
            continue
        if tok == "--":
            after_ddash = True
            i += 1
            continue
        if tok.startswith("--"):
            flag, eq, attached = tok.partition("=")
            if name in ("rg", "grep") and flag in ("--regexp", "--file"):
                first_supplied = True
            if name == "jq" and flag in ("--from-file", "--null-input"):
                first_supplied = True
            if flag in file_long and eq:
                paths.append(attached)
            if flag in long_vals and not eq:
                if flag in file_long and i + 1 < len(rest):
                    paths.append(rest[i + 1])
                i += 2
                continue
            i += 1
            continue
        if tok.startswith("-") and len(tok) > 1:
            chars = tok[1:]
            consumed_next = False
            for idx, ch in enumerate(chars):
                if name == "jq" and ch == "n":
                    first_supplied = True
                if ch in short_vals:
                    if name in ("rg", "grep") and ch in ("e", "f"):
                        first_supplied = True
                    if ch in file_short:
                        if idx + 1 < len(chars):
                            paths.append(chars[idx + 1 :])
                        elif i + 1 < len(rest):
                            paths.append(rest[i + 1])
                    if idx + 1 == len(chars):
                        consumed_next = True
                    break
            i += 2 if consumed_next else 1
            continue
        if skip_first and not first_supplied:
            first_supplied = True
        else:
            paths.append(tok)
        i += 1
    return paths


def _unsafe_path_token(raw: str) -> bool:
    if not raw or raw == "-":
        return False
    if raw.startswith("~"):
        return True
    if raw.startswith("/"):
        raw = posixpath.normpath(raw)
    parts = raw.split("/")
    if any(part.lower() in _SENSITIVE_PARTS for part in parts):
        return True
    if raw.startswith("/dev/") and raw != "/dev/null":
        return True
    return any(
        raw == prefix or raw.startswith(prefix + "/")
        for prefix in _SYSTEM_READ_DENY
    )


def classify_plan_bash(command: str) -> tuple[bool, str]:
    """Fail-closed structural read-only check for Plan Mode bash commands."""
    if "\x00" in command:
        return _deny(command)
    stripped = command.strip()
    if not stripped:
        return _deny(command)
    if any(_scan_shell(command)):
        return _deny(command)
    try:
        argv = shlex.split(command, posix=True)
    except ValueError:
        return _deny(command)
    if not argv:
        return _deny(command)
    name = _basename(argv[0])
    rest = argv[1:]
    if name == "git":
        return (True, "") if _git_readonly(argv) else _deny(command)
    if name == "find":
        find_parts = _split_find_args(rest)
        allowed = find_parts is not None and not _has_prefix(
            find_parts[0] + find_parts[2], _FIND_DENY
        )
    else:
        norm_rest = _normalize_long_options(name, rest)
        if norm_rest is None:
            return _deny(command)
        expanded = _expand_short_flags(
            norm_rest, _SHORT_VALUE_FLAGS.get(name, frozenset())
        )
        if name in ("rg", "grep"):
            allowed = not _has_prefix(expanded, _RG_DENY_PREFIX)
        elif name == "jq":
            allowed = not _has_prefix(expanded, _JQ_DENY)
        elif name in _READERS:
            allowed = not _has_prefix(expanded, ("-o", "--output", "--log"))
            if name == "tail":
                allowed = allowed and not _has_prefix(
                    expanded, ("-f", "-F", "--follow", "--pid", "--retry")
                )
            if name == "du":
                allowed = allowed and not _has_prefix(
                    expanded, ("--files0-from",)
                )
            if name == "file":
                allowed = allowed and not _has_prefix(
                    expanded,
                    (
                        "-f",
                        "--files-from",
                        "-C",
                        "--compile",
                        "-m",
                        "--magic-file",
                        "-s",
                        "--special-files",
                    ),
                )
        else:
            return _deny(command)
    if allowed and name != "find":
        follow_deny = _SYMLINK_FOLLOW_DENY.get(name)
        if follow_deny and _has_prefix(expanded, follow_deny):
            allowed = False
    if not allowed:
        return _deny(command)
    if any(_unsafe_path_token(p) for p in readonly_path_operands(argv)):
        return _deny(command)
    return True, ""


def resolve_readonly_bash_cwd(raw_cwd: str, roots: Sequence[Path]) -> Path:
    """Resolve bash cwd (default primary root) and enforce containment."""
    if not roots:
        return Path(raw_cwd).expanduser().resolve() if raw_cwd else Path.cwd()
    if not raw_cwd:
        return roots[0]
    resolved = Path(raw_cwd).expanduser().resolve()
    if any(resolved == r or r in resolved.parents for r in roots):
        return resolved
    raise PermissionError(f"Read-only cwd outside workspace roots: {raw_cwd}")


async def resolve_session_readonly_bash_target(
    runtime: NikaToolRuntime,
    session_id: str,
    raw_cwd: str = "",
    *,
    ledger: Any | None = None,
) -> tuple[Path, tuple[Path, ...]]:
    """Resolve read-only bash cwd and allowed roots like normal bash.

    Default cwd prefers the session's active worktree, then explicit /ws,
    then the primary workspace root. Operand roots follow the same order
    (top_talent stays scratch-only).
    """
    from .workspace import _session_explicit_workspace, _session_worktree

    mount = getattr(runtime, "workspace_mount", None)
    if mount is None:
        roots: tuple[Path, ...] = ()
        return resolve_readonly_bash_cwd(raw_cwd, roots), roots
    ident = runtime.get_identity(session_id)
    if ident is not None and str(ident.specialist) == "top_talent":
        roots = tuple(r.expanduser().resolve() for r in mount.scratch_roots)
        return resolve_readonly_bash_cwd(raw_cwd, roots), roots
    ordered: list[Path] = []
    wt = _session_worktree(runtime, session_id)
    ws = await _session_explicit_workspace(
        runtime, session_id, mount.roots, ledger
    )
    for candidate in (
        wt.path if wt is not None else None,
        ws,
        *mount.roots,
        *mount.scratch_roots,
    ):
        if candidate is not None:
            ordered.append(candidate.expanduser().resolve())
    roots = tuple(dict.fromkeys(ordered))
    effective_cwd = raw_cwd or (str(roots[0]) if roots else "")
    return resolve_readonly_bash_cwd(effective_cwd, roots), roots


def validate_readonly_operands(
    argv: Sequence[str],
    cwd: Path,
    roots: Sequence[Path],
    scratch_roots: Sequence[Path] = (),
) -> bool:
    """Ensure every path operand resolves inside roots and outside ~/.nika."""
    dot_nika_allowed = (*roots, *scratch_roots)
    for raw in readonly_path_operands(argv):
        if not raw or raw == "-":
            continue
        try:
            p = Path(raw)
            target = (p if p.is_absolute() else cwd / p).resolve()
        except (OSError, RuntimeError):
            return False
        if roots and not any(target == r or r in target.parents for r in roots):
            return False
        if ".nika" in target.parts and not any(
            target == s or s in target.parents for s in dot_nika_allowed
        ):
            return False
    return True


async def check_readonly_bash(
    runtime: NikaToolRuntime,
    arguments: Mapping[str, Any],
    session_id: str,
) -> tuple[bool, str]:
    """Validate bash arguments (device, detach, command, cwd, path roots)."""
    command = str(arguments.get("command") or "")
    device = str(arguments.get("device") or "").strip()
    if (device and device != "local") or arguments.get("detach"):
        return _deny(command)
    allowed, reason = classify_plan_bash(command)
    if not allowed:
        return False, reason
    raw_cwd = str(arguments.get("cwd") or "").strip()
    try:
        cwd, roots = await resolve_session_readonly_bash_target(
            runtime, session_id, raw_cwd
        )
    except (OSError, RuntimeError, PermissionError):
        return _deny(command)
    mount = getattr(runtime, "workspace_mount", None)
    scratch = (
        tuple(r.expanduser().resolve() for r in mount.scratch_roots)
        if mount is not None
        else ()
    )
    argv = shlex.split(command, posix=True)
    if not validate_readonly_operands(argv, cwd, roots, scratch):
        return _deny(command)
    return True, ""


_PLAN_CACHE: dict[str, tuple[str, bool]] = {}
_PLAN_CACHE_MAX = 256
_TASK_TAINTS: dict[str, bool] = {}


def record_task_plan_taint(task_id: str, tainted: bool) -> None:
    """Record synchronous task taint for OutermostToolRuntime catalog hiding."""
    if not task_id:
        return
    if len(_TASK_TAINTS) >= _PLAN_CACHE_MAX:
        _TASK_TAINTS.pop(next(iter(_TASK_TAINTS)), None)
    _TASK_TAINTS[task_id] = bool(tainted)


def is_task_tainted(task_id: str) -> bool:
    """Synchronous taint lookup populated when a task runtime is assembled."""
    return bool(_TASK_TAINTS.get(task_id, False))


def invalidate_plan_cache(session_id: str | None = None) -> None:
    """Drop cached plan-mode lookups after a mode flip or scope refresh."""
    if session_id is None:
        _PLAN_CACHE.clear()
        return
    _PLAN_CACHE.pop(session_id, None)


async def is_session_in_plan(
    ledger: NikaLedger, runtime: NikaToolRuntime, session_id: str
) -> bool:
    """Resolve plan mode from task taint or the owning thread's execution_mode."""
    identity = runtime.get_identity(session_id)
    if identity is None:
        return False
    cached = _PLAN_CACHE.get(session_id)
    if cached is not None and cached[0] == identity.task_id:
        return cached[1]
    in_plan = False
    task = await ledger.get_task(identity.task_id)
    if task is not None and task.plan_taint:
        in_plan = True
    elif task is not None:
        mode = await ledger.get_thread_execution_mode(task.thread_key)
        in_plan = mode == "plan"
    if len(_PLAN_CACHE) >= _PLAN_CACHE_MAX:
        _PLAN_CACHE.pop(next(iter(_PLAN_CACHE)), None)
    _PLAN_CACHE[session_id] = (identity.task_id, in_plan)
    return in_plan


def make_plan_guard(
    ledger: NikaLedger, runtime: NikaToolRuntime
) -> PreToolHook:
    """Build the built-in pre_tool guard enforcing read-only Plan Mode."""

    async def _guard(
        tool_name: str,
        arguments: Mapping[str, Any],
        session_id: str,
        specialist: str,
    ) -> tuple[bool, str]:
        if not await is_session_in_plan(ledger, runtime, session_id):
            return True, ""
        if tool_name == "bash":
            return await check_readonly_bash(runtime, arguments, session_id)
        if tool_name in PLAN_ALLOWED_ORCHESTRATION:
            return True, ""
        spec = next((s for s in runtime.catalog() if s.name == tool_name), None)
        if spec is None:
            return False, _PLAN_DENY_MSG.format(name=tool_name)
        call = NextToolCall(
            call_id="plan_guard",
            name=tool_name,
            arguments=json.dumps(dict(arguments), ensure_ascii=False),
            operation_id="plan_guard",
        )
        refined = runtime.refine_calls(
            (ValidatedCall(call=call, spec=spec, arguments=arguments),)
        )[0]
        if refined.spec.effect != ToolEffect.READ_ONLY:
            return False, _PLAN_DENY_MSG.format(name=tool_name)
        return True, ""

    return _guard


async def _submit_plan_impl(
    runtime: NikaToolRuntime,
    ledger: NikaLedger,
    args: Mapping[str, Any],
    ctx: ToolContext,
) -> Completed:
    identity = runtime.get_identity(ctx.session_id)
    if identity is None or not identity.task_id:
        return Completed(
            "submit_plan requires an active task session", is_error=True
        )
    goal = str(args.get("goal") or "").strip()
    steps = args.get("steps") or []
    if not goal or not isinstance(steps, list) or not steps:
        return Completed(
            "submit_plan requires non-empty goal and steps[]", is_error=True
        )
    plan: dict[str, Any] = {
        "title": str(args.get("title") or "")[:120],
        "background": str(args.get("background") or "")[:4000],
        "goal": goal[:2000],
        "files": [str(f)[:300] for f in list(args.get("files") or [])][:50],
        "steps": [str(s)[:600] for s in list(steps)][:20],
        "verification": [
            str(s)[:600] for s in list(args.get("verification") or [])
        ][:20],
        "risks": [str(s)[:600] for s in list(args.get("risks") or [])][:20],
    }
    watch = args.get("watch")
    if isinstance(watch, Mapping):
        plan["watch"] = {
            "wake_interval_sec": int(watch.get("wake_interval_sec") or 0),
            "match": str(watch.get("match") or "true"),
            "until": str(watch.get("until") or "false"),
        }
    from nika.core.progress import encode_waiting_approval, plan_approval_brief

    snapshot = encode_waiting_approval(
        plan_approval_brief(plan, scope="plan_approval"),
        requested_at=utc_now(),
    )
    ok = await ledger.mark_task_plan_pending(
        identity.task_id,
        json.dumps(plan, ensure_ascii=False),
        waiting_approval_json=snapshot,
    )
    if not ok:
        return Completed("No active task found for submit_plan", is_error=True)
    return Completed("计划已提交，等待用户拍板。")


SUBMIT_PLAN_SPEC = ToolSpec(
    name="submit_plan",
    description=(
        "在计划模式下提交实施计划（含可选 watch 盯盘），待批准后执行。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "background": {"type": "string"},
            "goal": {"type": "string"},
            "files": {"type": "array", "items": {"type": "string"}},
            "steps": {"type": "array", "items": {"type": "string"}},
            "verification": {"type": "array", "items": {"type": "string"}},
            "risks": {"type": "array", "items": {"type": "string"}},
            "watch": {"type": "object"},
        },
        "required": ["goal", "steps"],
        "additionalProperties": False,
    },
    effect=ToolEffect.NON_IDEMPOTENT,
)


def register_plan_tools(runtime: NikaToolRuntime, ledger: NikaLedger) -> None:
    """Register submit_plan and the built-in read-only Plan guard hook."""

    async def _submit(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        return await _submit_plan_impl(runtime, ledger, args, ctx)

    runtime.plan_ledger = ledger
    runtime.plan_taint_for_task = is_task_tainted
    runtime.register(SUBMIT_PLAN_SPEC, _submit)
    runtime.add_guard_hook(make_plan_guard(ledger, runtime))
