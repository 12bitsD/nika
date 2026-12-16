"""Dual Git-backed Wiki (work + personal) and line-ranged read tool.

Spec / Ownership:
- Reuses workspace.resolve_read_path / resolve_write_path for all containment,
  symlink, and protected-file invariants (no duplicated path containment).
- Owns H2-indexed search, serialized git upsert/revert with commit receipts,
  and top_talent scratch-only read isolation.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import secrets
import stat
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from nika.contracts import SpecialistId, TaskKind
from nika.core.doc_lint import format_doc_lint_notice, lint_document_markdown
from nika.core.markdown_sections import h2_outline
from nika.core.tool_actions import ActionSchema, ActionSpec
from nika.core.tools import WIKI_GIT_LOCK, NikaToolRuntime
from nika.memory.kb_search import _SCOPE_ATOM_RE
from nika.workspace.workspace import (
    HAS_NOFOLLOW_DIR_FD as _HAS_NOFOLLOW_DIR_FD,
)
from nika.workspace.workspace import (
    _session_explicit_workspace,
    resolve_dir_nofollow,
    resolve_read_path,
    resolve_write_path,
    walk_safe_files,
)

HEX_REV_RE = re.compile(r"^[0-9a-fA-F]{6,40}$")
_GIT_TIMEOUT_S = 30.0
_GIT_REV_PARSE = "rev-parse"
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


@dataclass(frozen=True)
class WikiMount:
    """Mounted Wiki repositories and optional scratch/knowledge read roots."""

    work: Path | None = None
    personal: Path | None = None
    scratch_roots: tuple[Path, ...] = ()
    repos: Mapping[str, Path] = field(default_factory=dict)
    memory_dir: Path | None = None
    skill_admin: Any | None = None
    cache_dir: Path | None = None

    def repo_map(self) -> dict[str, Path]:
        mapped = {
            str(name): root.expanduser().resolve()
            for name, root in self.repos.items()
        }
        if self.work is not None:
            mapped["work"] = self.work.expanduser().resolve()
        if self.personal is not None:
            mapped["personal"] = self.personal.expanduser().resolve()
        return mapped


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
    try:
        raw_text = md_file.read_text(encoding="utf-8", errors="ignore")
    except (FileNotFoundError, IsADirectoryError):
        return None
    lines = raw_text.splitlines()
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


def _search_single_repo(
    name: str, root: Path, terms: Sequence[str]
) -> list[tuple[int, str]]:
    resolved_root = root.expanduser().resolve()
    if not resolved_root.is_dir():
        return []
    md_files = [
        f
        for f in walk_safe_files(resolved_root, suffix=".md")
        if f.name != "INDEX.md"
    ]
    hits = [
        _score_and_format_file(name, resolved_root, f, terms) for f in md_files
    ]
    return [h for h in hits if h is not None]


def _search_repos(mount: WikiMount, repo_filter: str, query: str) -> Completed:
    """Search mounted Wiki repos and return top-8 matches with H2 line TOCs."""
    terms = [t.lower() for t in query.split() if t]
    if not terms:
        return Completed("query must be non-empty", is_error=True)
    repos = mount.repo_map()
    if repo_filter == "all":
        selected = list(repos.items())
    elif repo_filter in repos:
        selected = [(repo_filter, repos[repo_filter])]
    else:
        known = ", ".join(repos) or "none configured"
        return Completed(
            f"Unknown Wiki repo '{repo_filter}' (available: {known})",
            is_error=True,
        )
    scored: list[tuple[int, str]] = []
    for name, root in selected:
        scored.extend(_search_single_repo(name, root, terms))
    scored.sort(key=lambda item: item[0], reverse=True)
    if not scored:
        return Completed(f"No Wiki matches for query: {query}")
    return Completed("\n\n".join(text for _, text in scored[:8]))


def _wiki_sources(mount: WikiMount, repo_filter: str) -> list[Any]:
    from nika.memory.kb_search import SearchSource

    repos = mount.repo_map()
    if repo_filter == "all":
        selected = sorted(repos.items())
    elif repo_filter in repos:
        selected = [(repo_filter, repos[repo_filter])]
    else:
        known = ", ".join(repos) or "none configured"
        raise ValueError(
            f"Unknown Wiki repo '{repo_filter}' (available: {known})"
        )
    return [
        SearchSource(label=name, scope="wiki", root=root)
        for name, root in selected
        if root.is_dir()
    ]


_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_HEADING_LINE_RE = re.compile(r"^(#{1,6})\s")
_TOP_ITEM_RE = re.compile(r"^[-*+]\s")


@dataclass
class _MemoryScopeState:
    sections: dict[int, str] = field(default_factory=dict)
    atom: str = "global"
    pending: str | None = None
    fence: tuple[str, int] | None = None
    prev_blank: bool = True

    def section_scope(self) -> str:
        if self.pending is not None:
            return self.pending
        if not self.sections:
            return "global"
        return self.sections[max(self.sections)]


def _update_fence(state: _MemoryScopeState, stripped: str) -> bool:
    if state.fence is not None:
        char, length = state.fence
        if re.match(rf"^ {{0,3}}{re.escape(char)}{{{length},}}\s*$", stripped):
            state.fence = None
        return True
    m = _FENCE_OPEN_RE.match(stripped)
    if m:
        run = m.group(1)
        state.fence = (run[0], len(run))
        return True
    return False


def _apply_heading(line: str, level: int, state: _MemoryScopeState) -> str:
    state.sections = {lv: sc for lv, sc in state.sections.items() if lv < level}
    m = _SCOPE_ATOM_RE.search(line)
    parent = state.section_scope()
    scope = m.group(1).lower() if m else parent
    state.sections[level] = scope
    state.pending = scope
    state.atom = scope
    return scope


def _step_memory_scope(line: str, state: _MemoryScopeState) -> str:
    stripped = line.strip()
    if _update_fence(state, stripped):
        return state.atom
    if not stripped:
        state.prev_blank = True
        return state.atom
    head = _HEADING_LINE_RE.match(stripped)
    if head:
        scope = _apply_heading(line, len(head.group(1)), state)
    elif stripped.startswith("<!--") and stripped.endswith("-->"):
        m = _SCOPE_ATOM_RE.search(stripped)
        if m:
            state.pending = m.group(1).lower()
            state.atom = state.pending
        scope = state.atom
    else:
        scope = _apply_body_line(line, state)
    state.prev_blank = False
    return scope


def _apply_body_line(line: str, state: _MemoryScopeState) -> str:
    m = _SCOPE_ATOM_RE.search(line)
    if m:
        state.atom = m.group(1).lower()
        state.pending = None
    elif _TOP_ITEM_RE.match(line) or (
        state.prev_blank and not line[0].isspace()
    ):
        state.atom = state.section_scope()
        state.pending = None
    return state.atom


def _memory_file_scopes(fp: Path) -> dict[int, str]:
    """Map 1-based LF line numbers to fence-aware inherited atom scope."""
    from nika.memory.kb_search import _split_lf_lines

    try:
        raw = fp.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    state = _MemoryScopeState()
    return {
        idx: _step_memory_scope(line, state)
        for idx, line in enumerate(_split_lf_lines(raw), start=1)
    }


def _memory_source(
    memory_dir: Path | None, role: str, workspace: str
) -> Any | None:
    import hashlib

    from nika.memory.kb_search import SearchSource
    from nika.memory.memory_prefix import (
        _resolve_contained_file,
        _scope_allowed,
        _workspace_slug,
    )

    if memory_dir is None:
        return None
    root = memory_dir.expanduser().resolve()
    if not root.is_dir():
        return None
    candidates: list[Path] = []
    for sub in ("MEMORY.md",):
        p = _resolve_contained_file(root, root / sub)
        if p is not None and p.is_file():
            candidates.append(p.resolve())
    for subdir in ("domains", "topics"):
        base = root / subdir
        if base.is_dir() and not base.is_symlink():
            for md in sorted(base.glob("*.md")):
                p = _resolve_contained_file(root, md)
                if p is not None and p.is_file():
                    candidates.append(p.resolve())
    if role and re.fullmatch(r"[a-z0-9_-]+", role):
        rp = _resolve_contained_file(root, root / "roles" / f"{role}.md")
        if rp is not None and rp.is_file():
            candidates.append(rp.resolve())

    allowed_scopes = {"global", role}
    ws_slug = _workspace_slug(workspace)
    if ws_slug:
        allowed_scopes.add(f"workspace:{ws_slug}")
    ws_resolved = (
        str(Path(workspace).expanduser().resolve()) if workspace.strip() else ""
    )
    ws_hash = hashlib.sha256(ws_resolved.encode("utf-8")).hexdigest()[:16]
    hint_lower = f"{ws_resolved} {ws_slug}".lower()
    file_scopes = {fp.resolve(): _memory_file_scopes(fp) for fp in candidates}

    def _allowed(fp: Path, lno: int, _text: str) -> bool:
        try:
            resolved = fp.resolve()
        except OSError:
            return False
        mapping = file_scopes.get(resolved)
        if mapping is None:
            return False
        scope = mapping.get(lno)
        if scope is None:
            return False
        return _scope_allowed(scope, allowed_scopes, hint_lower)

    return SearchSource(
        label="memory",
        scope="memory",
        root=root,
        files=tuple(candidates),
        line_allowed=_allowed,
        cache_tag=f"v2;role={role};ws={ws_hash}",
    )


def _skill_sources(skill_admin: Any | None, role: str) -> list[Any]:
    from nika.memory.kb_search import SearchSource

    if skill_admin is None:
        return []
    available = skill_admin.available_for_role(role)
    names = [str(s["name"]) for s in available.get("skills", ())]
    paths = skill_admin.skill_paths(names, role=role)
    sources: list[Any] = []
    for raw in paths:
        skill_md = Path(raw).resolve()
        skill_dir = skill_md.parent
        if not skill_dir.is_dir():
            continue
        docs = tuple(walk_safe_files(skill_dir, suffix=".md"))
        sources.append(
            SearchSource(
                label=f"skill:{skill_dir.name}",
                scope="skill",
                root=skill_dir,
                files=docs or (skill_md,),
            )
        )
    return sources


def search_knowledge(
    mount: WikiMount,
    *,
    query: str,
    repo_filter: str = "all",
    scope: str = "wiki",
    mode: str = "hybrid",
    regex: bool = False,
    ignore_case: bool = False,
    context: int = 2,
    limit: int = 0,
    offset: int = 0,
    role: str = "main",
    workspace: str = "",
) -> Completed:
    """Search authorized Wiki / Memory / Skill sources with literal + semantic."""
    from nika.memory.kb_search import (
        LiteralOptions,
        collect_chunks,
        format_kb_report,
        literal_search,
        rank_chunks,
    )

    if not query.strip():
        return Completed("query must be non-empty", is_error=True)
    if scope not in ("wiki", "memory", "skill", "all"):
        return Completed(f"Unknown search scope: {scope}", is_error=True)
    if mode not in ("hybrid", "literal"):
        return Completed(f"Unknown search mode: {mode}", is_error=True)
    if context < 0 or limit < 0 or offset < 0:
        return Completed(
            "context, limit and offset must be >= 0", is_error=True
        )
    try:
        sources = []
        if scope in ("wiki", "all"):
            sources.extend(_wiki_sources(mount, repo_filter))
        if scope in ("memory", "all"):
            mem = _memory_source(mount.memory_dir, role, workspace)
            if mem is not None:
                sources.append(mem)
        if scope in ("skill", "all"):
            sources.extend(_skill_sources(mount.skill_admin, role))
        opts = LiteralOptions(
            regex=regex, ignore_case=ignore_case, context=context
        )
        literal_hits, engine = literal_search(query, sources, opts)
    except ValueError as exc:
        return Completed(str(exc), is_error=True)

    sem_hits: list[Any] = []
    sem_avail = False
    sem_note = "disabled"
    if mode == "hybrid" and sources:
        cache_root = (
            mount.cache_dir
            if mount.cache_dir is not None
            else Path.home() / ".nika" / "cache" / "kb_search"
        )
        chunks, vectors, _ = collect_chunks(
            sources, cache_root=cache_root, role=role, use_vectors=True
        )
        sem_hits, sem_avail, sem_note = rank_chunks(
            query, chunks, vectors, limit=8
        )
    text = format_kb_report(
        query,
        literal_hits,
        sem_hits,
        mode=mode,
        literal_engine=engine,
        semantic_available=sem_avail,
        semantic_note=sem_note,
        limit=limit,
        offset=offset,
    )
    return Completed(text, structured={"semantic_available": sem_avail})


def _git_run(cwd: Path, args: Sequence[str]) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        timeout=_GIT_TIMEOUT_S,
    )
    return proc.stdout.strip()


def git_head_sha(root: Path) -> str:
    """Return short HEAD SHA of a Wiki repository."""
    return _git_run(root, [_GIT_REV_PARSE, "--short", "HEAD"])


def _open_parent_nofollow(target: Path) -> int:
    return os.open(target.parent, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW)


def _is_link_or_junction(path: Path, st: os.stat_result) -> bool:
    isjunction = getattr(os.path, "isjunction", None)
    return stat.S_ISLNK(st.st_mode) or bool(
        isjunction is not None and isjunction(path)
    )


def _anchored_dir_nofollow(start_dir: Path, *, create: bool = False) -> Path:
    """Resolve start_dir from nearest real existing ancestor, no symlinks."""
    cur = start_dir
    while True:
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            pass
        else:
            if not _is_link_or_junction(cur, st):
                if not stat.S_ISDIR(st.st_mode):
                    raise NotADirectoryError(str(cur))
                rel_parts = start_dir.relative_to(cur).parts
                return resolve_dir_nofollow(cur, rel_parts, create=create)
        parent = cur.parent
        if parent == cur:
            raise PermissionError(f"No real ancestor directory: {start_dir}")
        cur = parent


def _rooted_dir_nofollow(
    directory: Path, root: Path | None, *, create: bool = False
) -> Path:
    if root is None:
        return _anchored_dir_nofollow(directory, create=create)
    base = root.resolve()
    try:
        rel_parts = directory.relative_to(base).parts
    except ValueError:
        raise PermissionError(f"Directory escapes root: {directory}") from None
    return resolve_dir_nofollow(base, rel_parts, create=create)


def _safe_parent_dir(
    target: Path, *, root: Path | None, create: bool = False
) -> Path:
    return _rooted_dir_nofollow(target.parent, root, create=create)


def _read_file_direct(target: Path, max_bytes: int | None) -> bytes:
    before = os.lstat(target)
    if _is_link_or_junction(target, before):
        raise PermissionError(f"Symlink read denied: {target}")
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(f"Not a regular file: {target}")
    with target.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError(f"Not a regular file: {target}")
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise OSError(f"File swapped before read: {target}")
        if max_bytes is not None and opened.st_size > max_bytes:
            raise ValueError(f"File exceeds 4 MiB read limit: {target}")
        data = stream.read()
    current = target.stat(follow_symlinks=False)
    if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
        raise OSError(f"File changed while reading: {target}")
    return data


def _read_file_nofollow(
    target: Path, max_bytes: int | None = None, *, root: Path | None = None
) -> bytes:
    """Read one regular file without following a swapped-in final symlink."""
    if not _HAS_NOFOLLOW_DIR_FD:
        safe_dir = _safe_parent_dir(target, root=root)
        return _read_file_direct(safe_dir / target.name, max_bytes)
    parent_fd = _open_parent_nofollow(target)
    try:
        file_fd = os.open(
            target.name, os.O_RDONLY | _O_NOFOLLOW, dir_fd=parent_fd
        )
        with os.fdopen(file_fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode):
                raise ValueError(f"Not a regular file: {target}")
            if max_bytes is not None and opened.st_size > max_bytes:
                raise ValueError(f"File exceeds 4 MiB read limit: {target}")
            data = stream.read()
            current = os.stat(
                target.name, dir_fd=parent_fd, follow_symlinks=False
            )
            if (current.st_dev, current.st_ino) != (
                opened.st_dev,
                opened.st_ino,
            ):
                raise OSError(f"File changed while reading: {target}")
            return data
    finally:
        os.close(parent_fd)


def _atomic_write_direct(target: Path, content: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    dir_before = os.lstat(target.parent)
    if _is_link_or_junction(target.parent, dir_before):
        raise PermissionError(f"Symlink directory denied: {target.parent}")
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        dir_after = os.lstat(target.parent)
        if _is_link_or_junction(target.parent, dir_after) or (
            (dir_after.st_dev, dir_after.st_ino)
            != (dir_before.st_dev, dir_before.st_ino)
        ):
            raise PermissionError(
                f"Parent directory changed during write: {target.parent}"
            )
        os.replace(temp_name, target)
        temp_name = ""
    finally:
        if temp_name:
            with contextlib.suppress(OSError):
                cur_dir = os.lstat(target.parent)
                if (cur_dir.st_dev, cur_dir.st_ino) == (
                    dir_before.st_dev,
                    dir_before.st_ino,
                ):
                    os.unlink(temp_name)


def _atomic_write_nofollow(
    target: Path, content: bytes, *, root: Path | None = None
) -> None:
    """Atomically replace target via a no-follow parent dirfd and temp file."""
    if not _HAS_NOFOLLOW_DIR_FD:
        safe_dir = _safe_parent_dir(target, root=root, create=True)
        _atomic_write_direct(safe_dir / target.name, content)
        return
    parent_fd = _open_parent_nofollow(target)
    temp_name: str | None = None
    try:
        for _ in range(16):
            candidate = f".{target.name}.{secrets.token_hex(8)}.tmp"
            try:
                temp_fd = os.open(
                    candidate,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW,
                    0o600,
                    dir_fd=parent_fd,
                )
            except FileExistsError:
                continue
            temp_name = candidate
            with os.fdopen(temp_fd, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            break
        if temp_name is None:
            raise FileExistsError(f"Cannot create temp file for {target}")
        os.replace(
            temp_name, target.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd
        )
        temp_name = None
    finally:
        if temp_name is not None:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temp_name, dir_fd=parent_fd)
        os.close(parent_fd)


def _git_path(root: Path, name: str) -> Path:
    raw = Path(_git_run(root, [_GIT_REV_PARSE, "--git-path", name]))
    return raw if raw.is_absolute() else root / raw


def _restore_uncommitted(
    target: Path,
    *,
    prior_bytes: bytes | None,
    index_path: Path,
    index_bytes: bytes | None,
    root: Path | None = None,
) -> None:
    if prior_bytes is None:
        if not _HAS_NOFOLLOW_DIR_FD:
            with contextlib.suppress(FileNotFoundError):
                safe_dir = _safe_parent_dir(target, root=root)
                (safe_dir / target.name).unlink(missing_ok=True)
        else:
            parent_fd = _open_parent_nofollow(target)
            try:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(target.name, dir_fd=parent_fd)
            finally:
                os.close(parent_fd)
    else:
        _atomic_write_nofollow(target, prior_bytes, root=root)
    if index_bytes is None:
        index_path.unlink(missing_ok=True)
    else:
        index_path.write_bytes(index_bytes)


def _upsert_sync(root: Path, spec: WikiUpsertSpec) -> str:
    """Write a Wiki page within its configured root and return a Git receipt."""
    target = _resolve_wiki_write(root, spec.rel_path)
    try:
        prior_bytes: bytes | None = _read_file_nofollow(target, root=root)
    except FileNotFoundError:
        prior_bytes = None
    content_bytes = spec.content.encode("utf-8")
    if not _HAS_NOFOLLOW_DIR_FD:
        _safe_parent_dir(target, root=root, create=True)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
    index_path = _git_path(root, "index")
    index_bytes = index_path.read_bytes() if index_path.exists() else None
    _atomic_write_nofollow(target, content_bytes, root=root)
    rel_clean = target.relative_to(root).as_posix()
    committed = False
    try:
        _git_run(root, ["add", "--", rel_clean])
        if not _git_run(root, ["status", "--porcelain", "--", rel_clean]):
            return format_unchanged_receipt(
                spec.repo_name, rel_clean, git_head_sha(root)
            )
        commit_msg = spec.message.strip() or f"wiki: update {rel_clean}"
        _git_run(root, ["commit", "-m", commit_msg, "--", rel_clean])
        committed = True
        notice = format_doc_lint_notice(lint_document_markdown(spec.content))
        return (
            f"📝 Wiki: {spec.repo_name}:{rel_clean} · rev "
            f"{git_head_sha(root)}{notice}"
        )
    except Exception:
        if not committed:
            _restore_uncommitted(
                target,
                prior_bytes=prior_bytes,
                index_path=index_path,
                index_bytes=index_bytes,
                root=root,
            )
        raise


def format_unchanged_receipt(repo_name: str, rel_path: str, sha: str) -> str:
    """Canonical Wiki receipt keeping `· rev <sha>` in a stable position."""
    return f"📝 Wiki: {repo_name}:{rel_path} · rev {sha} (unchanged)"


def _validate_revert_targets(root: Path, cleaned: str) -> None:
    toplevel = Path(
        _git_run(root, [_GIT_REV_PARSE, "--show-toplevel"])
    ).resolve()
    if toplevel != root.resolve():
        raise ValueError(f"Wiki root is not a Git repository root: {root}")
    if _git_path(root, "REVERT_HEAD").exists():
        raise RuntimeError("A git revert is already in progress")
    proc = subprocess.run(
        [
            "git",
            "diff-tree",
            "--no-commit-id",
            "-r",
            "--root",
            "--no-renames",
            "-z",
            cleaned,
        ],
        cwd=root,
        check=True,
        capture_output=True,
        timeout=_GIT_TIMEOUT_S,
    )
    tokens = [tok for tok in proc.stdout.split(b"\0") if tok]
    for idx in range(0, len(tokens) - 1, 2):
        meta = tokens[idx].decode("utf-8", errors="replace").split()
        rel_path = tokens[idx + 1].decode("utf-8", errors="surrogateescape")
        old_mode = meta[0].lstrip(":") if meta else ""
        new_mode = meta[1] if len(meta) > 1 else ""
        if "120000" in (old_mode, new_mode):
            raise ValueError(f"Refusing to revert symlink entry: {rel_path}")
        _resolve_wiki_write(root, rel_path)


def _revert_sync(root: Path, repo_name: str, rev: str) -> str:
    """Revert a commit after verifying none of its touched files are protected."""
    cleaned = rev.strip()
    if not HEX_REV_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid git revision: {rev}")
    _validate_revert_targets(root, cleaned)
    try:
        _git_run(root, ["revert", "--no-edit", cleaned])
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        subprocess.run(
            ["git", "revert", "--abort"],
            cwd=root,
            capture_output=True,
            timeout=_GIT_TIMEOUT_S,
        )
        raise
    sha = git_head_sha(root)
    return f"📝 Wiki reverted: {repo_name} ({cleaned}) · rev {sha}"


def _read_target_path(
    raw_path: str, repos: Mapping[str, Path], extra_roots: Sequence[Path]
) -> Path:
    """Resolve '<repo>:<rel>' or filesystem path against allowed read roots."""
    if ":" in raw_path:
        prefix, rel = raw_path.split(":", 1)
        if prefix in repos:
            return resolve_read_path(rel.lstrip("/"), (repos[prefix],))
    return resolve_read_path(raw_path, (*repos.values(), *extra_roots))


def _list_dir_direct(target: Path, *, root: Path | None = None) -> str | None:
    try:
        safe_dir = _rooted_dir_nofollow(target, root)
        with os.scandir(safe_dir) as entries:
            names = sorted(
                entry.name
                + ("/" if entry.is_dir(follow_symlinks=False) else "")
                for entry in entries
                if entry.name != ".git"
            )
    except NotADirectoryError:
        return None
    return "\n".join(names) if names else "(empty directory)"


def _list_dir_nofollow(target: Path, *, root: Path | None = None) -> str | None:
    if not _HAS_NOFOLLOW_DIR_FD:
        return _list_dir_direct(target, root=root)
    try:
        dir_fd = os.open(target, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW)
    except NotADirectoryError:
        return None
    try:
        entries = sorted(
            name
            + (
                "/"
                if stat.S_ISDIR(
                    os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode
                )
                else ""
            )
            for name in os.listdir(dir_fd)
            if name != ".git"
        )
        return "\n".join(entries) if entries else "(empty directory)"
    finally:
        os.close(dir_fd)


def format_read_slice(
    target: Path,
    start_line: int | None,
    end_line: int | None,
    *,
    root: Path | None = None,
) -> str:
    """Format a directory listing or 1-indexed line slice from target."""
    listing = _list_dir_nofollow(target, root=root)
    if listing is not None:
        return listing
    data = _read_file_nofollow(target, max_bytes=4 * 1024 * 1024, root=root)
    lines = data.decode("utf-8", errors="replace").splitlines()
    lo = max(1, start_line or 1)
    hi = min(len(lines), end_line or len(lines))
    selected = [f"L{idx}: {lines[idx - 1]}" for idx in range(lo, hi + 1)]
    return "\n".join(selected)


_SEARCH_PARAM_PROPS: dict[str, Any] = {
    "query": {
        "type": "string",
        "description": "检索词、固定字符串、正则（regex=true）或自然语言问题",
    },
    "repo": {
        "type": "string",
        "enum": ["all", "work", "personal"],
        "description": "Wiki 库过滤（仅 scope=wiki 时生效），默认 all",
    },
    "scope": {
        "type": "string",
        "enum": ["wiki", "memory", "skill", "all"],
        "description": "知识源范围：wiki(默认) / memory(当前角色可见记忆) / skill(当前角色可见技能) / all",
    },
    "mode": {
        "type": "string",
        "enum": ["hybrid", "literal"],
        "description": "hybrid(默认：字面行号 + H2 小节语义/分词相关度) 或 literal(仅字面精确行号)",
    },
    "regex": {
        "type": "boolean",
        "description": "true 按正则匹配字面行；false(默认) 按固定字符串匹配",
    },
    "ignore_case": {"type": "boolean", "description": "字面匹配忽略大小写"},
    "context": {
        "type": "integer",
        "minimum": 0,
        "maximum": 10,
        "description": "字面命中前后上下文行数，默认 2",
    },
    "limit": {
        "type": "integer",
        "minimum": 0,
        "description": "字面命中每页条数，默认 0 表示不按条数截断（超安全字节会自动分页并给出 offset）",
    },
    "offset": {
        "type": "integer",
        "minimum": 0,
        "description": "字面命中分页偏移（配合分页提示继续读取），默认 0",
    },
}

WIKI_ACTION_SCHEMA = ActionSchema(
    field="action",
    actions={
        "search": ActionSpec(
            required=("query",),
            properties=_SEARCH_PARAM_PROPS,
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
    description="检索或更新知识库：search 支持 Wiki/Memory/Skill 语义检索与精确行号",
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["search", "upsert", "revert"],
                "description": "search 检索，upsert 写入，revert 撤回",
            },
            **_SEARCH_PARAM_PROPS,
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


def _matching_read_root(target: Path, roots: Sequence[Path]) -> Path | None:
    matches = [
        resolved
        for resolved in (r.expanduser().resolve() for r in roots)
        if target == resolved or resolved in target.parents
    ]
    return max(matches, key=lambda r: len(r.parts)) if matches else None


def _make_read_handler(
    runtime: NikaToolRuntime,
    *,
    wiki_repos: Mapping[str, Path],
    read_roots: Sequence[Path],
    scratch_roots: Sequence[Path],
) -> Any:
    async def _handle_read(
        args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        raw_path = str(args["path"])
        ident = runtime.get_identity(ctx.session_id)
        if ident is not None and ident.specialist == SpecialistId.TOP_TALENT:
            if ":" in raw_path and not raw_path.startswith("/"):
                return Completed(
                    "top_talent read is limited to scratch directories",
                    is_error=True,
                )
            target = resolve_read_path(raw_path, scratch_roots)
            allowed_root = _matching_read_root(target, scratch_roots)
        else:
            mount = getattr(runtime, "workspace_mount", None)
            ws_roots: Sequence[Path] = getattr(mount, "roots", ()) or tuple(
                r for r in read_roots if r not in scratch_roots
            )
            ws = await _session_explicit_workspace(
                runtime, ctx.session_id, ws_roots
            )
            extra = (ws, *read_roots) if ws is not None else read_roots
            target = _read_target_path(raw_path, wiki_repos, extra)
            prefix = raw_path.split(":", 1)[0] if ":" in raw_path else ""
            candidates: Sequence[Path] = (
                (wiki_repos[prefix],)
                if prefix in wiki_repos
                else (*wiki_repos.values(), *extra)
            )
            allowed_root = _matching_read_root(target, candidates)
        return Completed(
            format_read_slice(
                target,
                _optional_int(args, "start_line"),
                _optional_int(args, "end_line"),
                root=allowed_root,
            )
        )

    return _handle_read


def register_read_tool(
    runtime: NikaToolRuntime,
    *,
    read_roots: Sequence[Path],
    scratch_roots: Sequence[Path],
    wiki_repos: Mapping[str, Path] | None = None,
) -> None:
    """Register 'read' for workspace/wiki roots; top_talent stays in scratch."""
    runtime.register(
        READ_TOOL_SPEC,
        _make_read_handler(
            runtime,
            wiki_repos=wiki_repos or {},
            read_roots=read_roots,
            scratch_roots=scratch_roots,
        ),
        roles=["main", "coder", "doc_research", "eval", "top_talent"],
    )


def _wiki_specs_for_repos(
    repo_names: Sequence[str],
) -> tuple[ToolSpec, ActionSchema]:
    names = [name for name in repo_names if name != "all"]
    top_props = dict(WIKI_TOOL_SPEC.parameters["properties"])
    top_props["repo"] = {
        **top_props["repo"],
        "enum": ["all", *names],
    }
    spec = replace(
        WIKI_TOOL_SPEC,
        parameters={**WIKI_TOOL_SPEC.parameters, "properties": top_props},
    )
    actions: dict[str, ActionSpec] = {}
    for name, action in WIKI_ACTION_SCHEMA.actions.items():
        props = dict(action.properties)
        if "repo" in props:
            allowed = ["all", *names] if name == "search" else names
            props["repo"] = {**props["repo"], "enum": allowed}
        actions[name] = replace(action, properties=props)
    return spec, replace(WIKI_ACTION_SCHEMA, actions=actions)


def _refine_wiki_spec(spec: ToolSpec, args: Mapping[str, Any]) -> ToolSpec:
    if args.get("action") == "search":
        return replace(
            spec,
            mode=ToolExecutionMode.PARALLEL,
            resources=(),
            effect=ToolEffect.READ_ONLY,
        )
    return spec


def register_wiki_tool(runtime: NikaToolRuntime, mount: WikiMount) -> None:
    """Register the 'wiki' tool for the mounted Wiki repositories."""
    wiki_lock = asyncio.Lock()
    repos = mount.repo_map()
    wiki_spec, wiki_actions = _wiki_specs_for_repos(list(repos))

    async def _handle_wiki(
        args: Mapping[str, Any], ctx: ToolContext
    ) -> Completed:
        action = str(args["action"])
        repo_name = str(args.get("repo", "all"))
        if action == "search":
            ident = runtime.get_identity(ctx.session_id)
            role = str(ident.specialist) if ident is not None else "main"
            ws_mount = getattr(runtime, "workspace_mount", None)
            ws_roots: Sequence[Path] = getattr(ws_mount, "roots", ())
            ws = (
                await _session_explicit_workspace(
                    runtime, ctx.session_id, ws_roots
                )
                if ws_roots
                else None
            )
            return await asyncio.to_thread(
                search_knowledge,
                mount,
                query=str(args.get("query", "")),
                repo_filter=repo_name,
                scope=str(args.get("scope", "wiki")),
                mode=str(args.get("mode", "hybrid")),
                regex=bool(args.get("regex", False)),
                ignore_case=bool(args.get("ignore_case", False)),
                context=int(args.get("context", 2)),
                limit=int(args.get("limit", 0)),
                offset=int(args.get("offset", 0)),
                role=role,
                workspace=str(ws) if ws is not None else "",
            )
        if repo_name == "all":
            return Completed(
                "repo 'all' is reserved for search; specify one Wiki repo",
                is_error=True,
            )
        if repo_name not in repos:
            known = ", ".join(repos) or "none configured"
            return Completed(
                f"Unknown Wiki repo '{repo_name}' (available: {known})",
                is_error=True,
            )
        ident = runtime.get_identity(ctx.session_id)
        if ident is not None and ident.kind == TaskKind.CONSULT:
            return Completed("Consult peer review is read-only", is_error=True)

        async def _write_and_record() -> str:
            receipt = await _run_wiki_write(
                action, repo_name, repos[repo_name], args
            )
            runtime.record_wiki_receipt(ctx.session_id, receipt.splitlines()[0])
            return receipt

        async with wiki_lock:
            write_task = asyncio.create_task(_write_and_record())
            try:
                receipt = await asyncio.shield(write_task)
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    await write_task
                raise
        return Completed(receipt)

    runtime.register(
        wiki_spec,
        _handle_wiki,
        refiner=_refine_wiki_spec,
        roles=["main", "doc_research"],
        actions=wiki_actions,
    )


def register_wiki_tools(
    runtime: NikaToolRuntime,
    mount: WikiMount,
    extra_read_roots: Sequence[Path] = (),
) -> None:
    """Register 'wiki' (serialized writes) and 'read' tools onto runtime."""
    register_wiki_tool(runtime, mount)
    register_read_tool(
        runtime,
        read_roots=extra_read_roots,
        scratch_roots=mount.scratch_roots,
        wiki_repos=mount.repo_map(),
    )
