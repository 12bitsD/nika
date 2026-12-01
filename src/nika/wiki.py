"""Dual Git-backed Wiki (work + personal) and line-ranged read tool.

Spec / Ownership:
- Reuses workspace.resolve_read_path / resolve_write_path for all containment,
  symlink, and protected-file invariants (no duplicated path containment).
- Owns H2-indexed search, serialized git upsert/revert with commit receipts,
  and top_talent scratch-only read isolation.
"""

from __future__ import annotations

import asyncio
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from .contracts import SpecialistId, TaskKind
from .markdown_sections import h2_outline
from .tool_actions import ActionSchema, ActionSpec
from .tools import WIKI_GIT_LOCK, NikaToolRuntime
from .workspace import resolve_read_path, resolve_write_path

HEX_REV_RE = re.compile(r"^[0-9a-fA-F]{6,40}$")


@dataclass(frozen=True)
class WikiMount:
    """Mounted work/personal Wiki repositories and optional scratch read roots."""

    work: Path
    personal: Path
    scratch_roots: tuple[Path, ...] = ()

    def repo_map(self) -> dict[str, Path]:
        return {
            "work": self.work.expanduser().resolve(),
            "personal": self.personal.expanduser().resolve(),
        }


def _resolve_wiki_write(root: Path, rel_path: str) -> Path:
    """Validate and resolve a Wiki write path via the shared path containment."""
    cleaned = rel_path.strip().lstrip("/")
    if not cleaned:
        raise ValueError("path must point to a file inside repository")
    return resolve_write_path(cleaned, (root,))


def _toc_span(headings: Sequence[tuple[int, str]], pos: int, total: int) -> str:
    start, title = headings[pos]
    end = headings[pos + 1][0] - 1 if pos + 1 < len(headings) else total
    return f"  L{start}-L{end} {title}"


def _h2_toc(lines: Sequence[str]) -> list[str]:
    headings = [(idx + 1, line.strip()) for idx, line in h2_outline(lines)]
    total = len(lines)
    return [_toc_span(headings, pos, total) for pos in range(len(headings))]


def _frontmatter_summary(lines: Sequence[str]) -> str:
    if not lines or lines[0].strip() != "---":
        return lines[0].strip() if lines else ""
    end_idx = next(
        (i for i in range(1, min(len(lines), 30)) if lines[i].strip() == "---"),
        0,
    )
    if end_idx == 0:
        return lines[0].strip()
    return " | ".join(ln.strip() for ln in lines[1:end_idx] if ln.strip())


def _matching_snippets(lines: Sequence[str], terms: Sequence[str]) -> str:
    hits = [
        f"  L{idx}: {line.strip()[:120]}"
        for idx, line in enumerate(lines, start=1)
        if any(t in line.lower() for t in terms)
    ]
    return "\n".join(hits[:3])


def _score_and_format_file(
    repo_name: str, root: Path, md_file: Path, terms: Sequence[str]
) -> tuple[int, str] | None:
    lines = md_file.read_text(encoding="utf-8", errors="ignore").splitlines()
    rel = str(md_file.relative_to(root))
    haystack = f"{rel.lower()}\n" + "\n".join(lines).lower()
    matched_count = sum(1 for t in terms if t in haystack)
    if matched_count == 0:
        return None
    toc = "\n".join(_h2_toc(lines)) or "  (no ## H2 sections)"
    body = _matching_snippets(lines, terms)
    entry = f"[{repo_name}:{rel}] {_frontmatter_summary(lines)}\nTOC:\n{toc}"
    return matched_count, (f"{entry}\nMatches:\n{body}" if body else entry)


@dataclass(frozen=True)
class WikiUpsertSpec:
    """Parameters for a single Git-committed Wiki file upsert."""

    repo_name: str
    rel_path: str
    content: str
    message: str


def _safe_search_markdown_file(root: Path, candidate: Path) -> Path | None:
    try:
        current = root
        for part in candidate.relative_to(root).parts:
            current = current / part
            if current.is_symlink():
                return None
        if not candidate.is_file():
            return None
        resolved = candidate.resolve()
    except (OSError, RuntimeError):
        return None
    if resolved == root or root not in resolved.parents:
        return None
    return candidate


def _search_single_repo(
    name: str, root: Path, terms: Sequence[str]
) -> list[tuple[int, str]]:
    resolved_root = root.expanduser().resolve()
    if not resolved_root.is_dir():
        return []
    md_files: list[Path] = []
    for candidate in sorted(resolved_root.rglob("*.md")):
        if ".git" in candidate.parts or candidate.name == "INDEX.md":
            continue
        safe_file = _safe_search_markdown_file(resolved_root, candidate)
        if safe_file is not None:
            md_files.append(safe_file)
    hits = [
        _score_and_format_file(name, resolved_root, f, terms) for f in md_files
    ]
    return [h for h in hits if h is not None]


def _search_repos(mount: WikiMount, repo_filter: str, query: str) -> Completed:
    """Search mounted Wiki repos and return top-8 matches with H2 line TOCs."""
    terms = [t.lower() for t in re.split(r"\s+", query.strip()) if t.strip()]
    if not terms:
        return Completed("query must be non-empty", is_error=True)
    repos = mount.repo_map()
    selected = (
        list(repos.items())
        if repo_filter == "all"
        else [(repo_filter, repos[repo_filter])]
    )
    scored: list[tuple[int, str]] = []
    for name, root in selected:
        scored.extend(_search_single_repo(name, root, terms))
    scored.sort(key=lambda item: item[0], reverse=True)
    if not scored:
        return Completed(f"No Wiki matches for query: {query}")
    return Completed("\n\n".join(text for _, text in scored[:8]))


def _git_run(cwd: Path, args: Sequence[str]) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        timeout=30.0,
    )
    return proc.stdout.strip()


def git_head_sha(root: Path) -> str:
    """Return short HEAD SHA of a Wiki repository."""
    return _git_run(root, ["rev-parse", "--short", "HEAD"])


def _upsert_sync(root: Path, spec: WikiUpsertSpec) -> str:
    """Write a Wiki page within its configured root and return a Git receipt."""
    target = _resolve_wiki_write(root, spec.rel_path)
    prior_bytes = target.read_bytes() if target.is_file() else None
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(spec.content, encoding="utf-8")
    rel_clean = str(target.relative_to(root))
    try:
        _git_run(root, ["add", "--", rel_clean])
        status = _git_run(root, ["status", "--porcelain", "--", rel_clean])
        if not status:
            sha = git_head_sha(root)
            return (
                f"📝 Wiki: {spec.repo_name}:{rel_clean} (unchanged) · rev {sha}"
            )
        commit_msg = spec.message.strip() or f"wiki: update {rel_clean}"
        _git_run(root, ["commit", "-m", commit_msg, "--", rel_clean])
        sha = git_head_sha(root)
        return f"📝 Wiki: {spec.repo_name}:{rel_clean} · rev {sha}"
    except Exception:
        if prior_bytes is None:
            target.unlink(missing_ok=True)
        else:
            target.write_bytes(prior_bytes)
        subprocess.run(
            ["git", "reset", "-q", "--", rel_clean],
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
            timeout=30.0,
        )
        raise


def _revert_sync(root: Path, repo_name: str, rev: str) -> str:
    """Revert a commit after verifying none of its touched files are protected."""
    cleaned = rev.strip()
    if not HEX_REV_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid git revision: {rev}")
    touched = _git_run(
        root,
        ["diff-tree", "--no-commit-id", "--name-only", "-r", "--root", cleaned],
    )
    for rel_line in touched.splitlines():
        if rel_line.strip():
            _resolve_wiki_write(root, rel_line.strip())
    try:
        _git_run(root, ["revert", "--no-edit", cleaned])
    except subprocess.CalledProcessError:
        subprocess.run(
            ["git", "revert", "--abort"], cwd=root, capture_output=True
        )
        raise
    sha = git_head_sha(root)
    return f"📝 Wiki reverted: {repo_name} ({cleaned}) · rev {sha}"


def _read_target_path(
    raw_path: str, mount: WikiMount, extra_roots: Sequence[Path]
) -> Path:
    """Resolve '<repo>:<rel>' or filesystem path against allowed read roots."""
    repos = mount.repo_map()
    if ":" in raw_path:
        prefix, rel = raw_path.split(":", 1)
        if prefix in repos:
            return resolve_read_path(rel.lstrip("/"), (repos[prefix],))
    return resolve_read_path(raw_path, (*repos.values(), *extra_roots))


def format_read_slice(
    target: Path, start_line: int | None, end_line: int | None
) -> str:
    """Format a directory listing or 1-indexed line slice from target."""
    if target.is_dir():
        entries = sorted(
            p.name + ("/" if p.is_dir() else "")
            for p in target.iterdir()
            if p.name != ".git"
        )
        return "\n".join(entries) if entries else "(empty directory)"
    if not target.is_file():
        raise FileNotFoundError(f"Not found: {target}")
    if target.stat().st_size > 4 * 1024 * 1024:
        raise ValueError(f"File exceeds 4 MiB read limit: {target}")
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    lo = max(1, start_line or 1)
    hi = min(len(lines), end_line or len(lines))
    selected = [f"L{idx}: {lines[idx - 1]}" for idx in range(lo, hi + 1)]
    return "\n".join(selected)


WIKI_ACTION_SCHEMA = ActionSchema(
    field="action",
    actions={
        "search": ActionSpec(
            required=("query",),
            properties={
                "query": {"type": "string", "description": "搜索关键词"},
                "repo": {
                    "type": "string",
                    "enum": ["all", "work", "personal"],
                    "description": "搜索范围，默认 all",
                },
            },
        ),
        "upsert": ActionSpec(
            required=("repo", "path", "content"),
            properties={
                "repo": {
                    "type": "string",
                    "enum": ["work", "personal"],
                    "description": "目标知识库",
                },
                "path": {"type": "string", "description": "库内相对路径"},
                "content": {
                    "type": "string",
                    "description": "完整 Markdown 内容",
                },
                "message": {"type": "string", "description": "Git 提交说明"},
            },
        ),
        "revert": ActionSpec(
            required=("repo", "rev"),
            properties={
                "repo": {
                    "type": "string",
                    "enum": ["work", "personal"],
                    "description": "目标知识库",
                },
                "rev": {"type": "string", "description": "要撤回的提交号"},
            },
        ),
    },
)

WIKI_TOOL_SPEC = ToolSpec(
    name="wiki",
    description="检索或更新工作/个人知识库（回复需保留 Git rev 回执）",
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["search", "upsert", "revert"],
                "description": "search 检索，upsert 写入，revert 撤回",
            },
            "repo": {
                "type": "string",
                "enum": ["all", "work", "personal"],
                "description": "目标知识库，search 默认 all",
            },
            "query": {"type": "string"},
            "path": {"type": "string"},
            "content": {"type": "string"},
            "message": {"type": "string"},
            "rev": {"type": "string", "description": "revert 时的提交号"},
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    resources=(WIKI_GIT_LOCK,),
    effect=ToolEffect.NON_IDEMPOTENT,
)

READ_TOOL_SPEC = ToolSpec(
    name="read",
    description="读取文件、目录或知识库章节（支持 <repo>:<路径> 与行范围）",
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1},
            "start_line": {"type": ["integer", "null"], "minimum": 1},
            "end_line": {"type": ["integer", "null"], "minimum": 1},
        },
        "required": ["path"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.PARALLEL,
    effect=ToolEffect.READ_ONLY,
)


async def _run_wiki_write(
    action: str, repo_name: str, root: Path, args: Mapping[str, Any]
) -> str:
    """Dispatch validated Wiki write action ('upsert' or 'revert') on threadpool."""
    if action == "upsert":
        spec = WikiUpsertSpec(
            repo_name=repo_name,
            rel_path=str(args.get("path", "")),
            content=str(args.get("content", "")),
            message=str(args.get("message", "")),
        )
        return await asyncio.to_thread(_upsert_sync, root, spec)
    return await asyncio.to_thread(
        _revert_sync, root, repo_name, str(args.get("rev", ""))
    )


def _optional_int(args: Mapping[str, Any], key: str) -> int | None:
    val = args.get(key)
    return int(val) if val is not None else None


def _make_read_handler(
    runtime: NikaToolRuntime,
    mount: WikiMount,
    extra_read_roots: Sequence[Path],
) -> Any:
    def _handle_read(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        raw_path = str(args["path"])
        ident = runtime.get_identity(ctx.session_id)
        target = (
            resolve_read_path(raw_path, mount.scratch_roots)
            if ident is not None and ident.specialist == SpecialistId.TOP_TALENT
            else _read_target_path(raw_path, mount, extra_read_roots)
        )
        return Completed(
            format_read_slice(
                target,
                _optional_int(args, "start_line"),
                _optional_int(args, "end_line"),
            )
        )

    return _handle_read


def _refine_wiki_spec(spec: ToolSpec, args: Mapping[str, Any]) -> ToolSpec:
    if args.get("action") == "search":
        return replace(
            spec,
            mode=ToolExecutionMode.PARALLEL,
            resources=(),
            effect=ToolEffect.READ_ONLY,
        )
    return spec


def register_wiki_tools(
    runtime: NikaToolRuntime,
    mount: WikiMount,
    extra_read_roots: Sequence[Path] = (),
) -> None:
    """Register 'wiki' (serialized writes) and 'read' tools onto runtime."""
    wiki_lock = asyncio.Lock()

    async def _handle_wiki(
        args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        action = str(args["action"])
        repo_name = str(args.get("repo", "all"))
        if action == "search":
            return await asyncio.to_thread(
                _search_repos, mount, repo_name, str(args.get("query", ""))
            )
        repos = mount.repo_map()
        if repo_name not in repos:
            return Completed("repo must be 'work' or 'personal'", is_error=True)
        ident = runtime.get_identity(ctx.session_id)
        if ident is not None and ident.kind == TaskKind.CONSULT:
            return Completed("Consult peer review is read-only", is_error=True)
        async with wiki_lock:
            receipt = await _run_wiki_write(
                action, repo_name, repos[repo_name], args
            )
        runtime.record_wiki_receipt(ctx.session_id, receipt)
        return Completed(receipt)

    runtime.register(
        WIKI_TOOL_SPEC,
        _handle_wiki,
        refiner=_refine_wiki_spec,
        roles=["main", "doc_research"],
        actions=WIKI_ACTION_SCHEMA,
    )
    runtime.register(
        READ_TOOL_SPEC,
        _make_read_handler(runtime, mount, extra_read_roots),
        roles=["main", "coder", "doc_research", "eval", "top_talent"],
    )
