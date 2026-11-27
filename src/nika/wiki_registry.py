"""Plugin-based multi-repo Wiki Registry, progressive disclosure, lint & backflow.

Spec / Ownership:
- Config-driven Wiki Registry loading NikaConfig.wikis (0h, WorkWiki, or any
  additional repo configured in ~/.nika/config.toml with zero code change).
- Progressive disclosure: wiki_locate -> wiki_read -> wiki_propose_or_write.
- Enforces hard-deny on AGENTS.md, CLAUDE.md, skills/**, specialists/**, .git/**
  via workspace.resolve_write_path, plus per-repo draft/proposed boundaries,
  pre_read_hook, validate_cmd (rollback on fail), post_write_cmd & git commit.
"""

from __future__ import annotations

import asyncio
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from .config import WikiRepoConfig
from .contracts import TaskKind
from .tools import NikaToolRuntime
from .workspace import resolve_read_path, resolve_write_path

_STATE_RE = re.compile(r"^state:\s*(\S+)", re.MULTILINE)
_UPDATED_RE = re.compile(r"^updated:\s*(\d{4}-\d{2}-\d{2})", re.MULTILINE)
_TITLE_RE = re.compile(r"^title:\s*(.+)$", re.MULTILINE)
_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)")
_MDLINK_RE = re.compile(r"\]\(([^)#\s]+\.md)\)")
_PROTECTED_STATES = frozenset({"active", "confirmed", "verified", "canonical"})


@dataclass(frozen=True)
class WikiLintReport:
    """Weekly Wiki health report across all registered repositories."""

    orphan_pages: tuple[str, ...]
    stale_pages: tuple[str, ...]
    conflicting_titles: tuple[str, ...]
    inbox_backlog: tuple[str, ...]


def _parse_frontmatter(text: str) -> tuple[str, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return "", text
    end_idx = next(
        (i for i in range(1, min(len(lines), 40)) if lines[i].strip() == "---"),
        0,
    )
    if end_idx == 0:
        return "", text
    fm = "\n".join(lines[1:end_idx])
    body = "\n".join(lines[end_idx + 1 :])
    return fm, body


def _extract_meta(text: str) -> tuple[str, str, str]:
    fm, _ = _parse_frontmatter(text)
    state_m = _STATE_RE.search(fm)
    upd_m = _UPDATED_RE.search(fm)
    title_m = _TITLE_RE.search(fm)
    return (
        state_m.group(1).strip().lower() if state_m else "",
        upd_m.group(1).strip() if upd_m else "",
        title_m.group(1).strip().strip("\"'") if title_m else "",
    )


def _h2_outline(lines: Sequence[str]) -> list[str]:
    return [
        f"L{idx}: {ln.strip()}"
        for idx, ln in enumerate(lines, start=1)
        if ln.startswith("## ")
    ]


def _extract_section(text: str, section: str) -> str:
    lines = text.splitlines()
    wanted = section.strip().lower()
    start = -1
    for idx, ln in enumerate(lines):
        if ln.startswith("## ") and ln[3:].strip().lower() == wanted:
            start = idx
            break
    if start < 0:
        return ""
    end = len(lines)
    for idx in range(start + 1, len(lines)):
        if lines[idx].startswith("## "):
            end = idx
            break
    return "\n".join(lines[start:end]).strip()


def _run_cmd(cwd: Path, cmd: Sequence[str], *, check: bool = True) -> str:
    proc = subprocess.run(
        list(cmd),
        cwd=cwd,
        check=check,
        capture_output=True,
        text=True,
    )
    return (proc.stdout or proc.stderr).strip()


def _is_git_repo(root: Path) -> bool:
    return (root / ".git").exists()


def _ensure_frontmatter_state(content: str, required_state: str) -> str:
    if not required_state:
        return content
    fm, body = _parse_frontmatter(content)
    if not fm:
        today = datetime.now(UTC).strftime("%Y-%m-%d")
        return (
            f"---\nstate: {required_state}\nupdated: {today}\n---\n\n"
            f"{content.lstrip()}"
        )
    if _STATE_RE.search(fm):
        new_fm = _STATE_RE.sub(f"state: {required_state}", fm, count=1)
    else:
        new_fm = f"{fm}\nstate: {required_state}"
    return f"---\n{new_fm}\n---\n{body}"


class WikiRegistry:
    """Config-driven registry of Markdown/Git Wiki repositories."""

    def __init__(self, repos: Mapping[str, WikiRepoConfig]) -> None:
        self._repos: dict[str, WikiRepoConfig] = dict(repos)

    def names(self) -> tuple[str, ...]:
        """Return configured repository names."""
        return tuple(self._repos.keys())

    def get(self, name: str) -> WikiRepoConfig:
        """Look up one repository config or raise KeyError."""
        if name not in self._repos:
            known = ", ".join(sorted(self._repos)) or "(none)"
            raise KeyError(f"Unknown wiki repo '{name}' (known: {known})")
        return self._repos[name]

    def _run_pre_read_hook(self, cfg: WikiRepoConfig) -> None:
        if not cfg.pre_read_hook:
            return
        root = cfg.root_path.expanduser().resolve()
        if not root.is_dir():
            return
        _run_cmd(root, cfg.pre_read_hook, check=False)

    def locate_sync(self, repo: str, query: str, *, limit: int = 8) -> str:
        """Search one or all repos and return compact metadata + H2 cards."""
        terms = [t.lower() for t in re.split(r"\s+", query.strip()) if t]
        if not terms:
            raise ValueError("query must be non-empty")
        targets = (
            list(self._repos.values())
            if repo == "all"
            else [self.get(repo)]
        )
        scored: list[tuple[int, str]] = []
        for cfg in targets:
            self._run_pre_read_hook(cfg)
            scored.extend(self._scan_repo(cfg, terms))
        scored.sort(key=lambda item: item[0], reverse=True)
        if not scored:
            return f"No Wiki matches for query: {query}"
        return "\n\n".join(card for _, card in scored[:limit])

    def _scan_repo(
        self, cfg: WikiRepoConfig, terms: Sequence[str]
    ) -> list[tuple[int, str]]:
        root = cfg.root_path.expanduser().resolve()
        if not root.is_dir():
            return []
        out: list[tuple[int, str]] = []
        for md in sorted(root.rglob("*.md")):
            if ".git" in md.parts or md.name == "INDEX.md":
                continue
            text = md.read_text(encoding="utf-8", errors="ignore")
            rel = str(md.relative_to(root))
            hay = f"{rel.lower()}\n{text.lower()}"
            hits = sum(1 for t in terms if t in hay)
            if hits == 0:
                continue
            state, updated, title = _extract_meta(text)
            outline = "; ".join(_h2_outline(text.splitlines())[:6])
            meta = f"state={state or 'none'} updated={updated or 'n/a'}"
            card = (
                f"[{cfg.name}:{rel}] {title or md.stem} ({meta})\n"
                f"  H2: {outline or '(none)'}"
            )
            out.append((hits, card))
        return out

    def read_sync(
        self, repo: str, rel_path: str, *, section: str = ""
    ) -> str:
        """Read frontmatter + requested H2 section (defaults to Agent Context)."""
        cfg = self.get(repo)
        self._run_pre_read_hook(cfg)
        root = cfg.root_path.expanduser().resolve()
        target = resolve_read_path(rel_path.lstrip("/"), (root,))
        if not target.is_file():
            raise FileNotFoundError(f"Wiki file not found: {repo}:{rel_path}")
        text = target.read_text(encoding="utf-8", errors="replace")
        fm, _ = _parse_frontmatter(text)
        chosen = section.strip() or "Agent Context"
        sec_text = _extract_section(text, chosen)
        if sec_text:
            prefix = f"---\n{fm}\n---\n\n" if fm else ""
            return f"{prefix}{sec_text}"
        if section.strip():
            raise ValueError(f"Section '## {section}' not found in {rel_path}")
        return text

    def _enforce_write_boundary(
        self,
        cfg: WikiRepoConfig,
        root: Path,
        target: Path,
        content: str,
        *,
        curate_authorized: bool,
    ) -> str:
        rel_clean = str(target.relative_to(root)).replace("\\", "/")
        if not curate_authorized and cfg.default_write_dir:
            allowed_prefix = cfg.default_write_dir.strip("/").rstrip("/") + "/"
            if not rel_clean.startswith(allowed_prefix):
                raise PermissionError(
                    f"Unauthorized write outside '{allowed_prefix}' in "
                    f"repo '{cfg.name}': {rel_clean}"
                )
        if not curate_authorized and target.is_file():
            existing_state, _, _ = _extract_meta(
                target.read_text(encoding="utf-8", errors="ignore")
            )
            if existing_state in _PROTECTED_STATES:
                raise PermissionError(
                    f"Cannot overwrite '{existing_state}' page without "
                    f"explicit curate authorization: {cfg.name}:{rel_clean}"
                )
        if not curate_authorized and cfg.default_state:
            return _ensure_frontmatter_state(content, cfg.default_state)
        return content

    def _validate_and_postprocess(
        self,
        cfg: WikiRepoConfig,
        root: Path,
        target: Path,
        prior_text: str | None,
    ) -> None:
        if cfg.validate_cmd:
            proc = subprocess.run(
                list(cfg.validate_cmd),
                cwd=root,
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                if prior_text is None:
                    target.unlink(missing_ok=True)
                else:
                    target.write_text(prior_text, encoding="utf-8")
                detail = (proc.stderr or proc.stdout).strip()[:300]
                raise ValueError(
                    f"Wiki validation failed for '{cfg.name}': {detail}"
                )
        if cfg.post_write_cmd:
            _run_cmd(root, cfg.post_write_cmd, check=True)

    def propose_or_write_sync(
        self,
        repo: str,
        rel_path: str,
        content: str,
        *,
        message: str = "",
        curate_authorized: bool = False,
    ) -> str:
        """Write/propose one page obeying repo boundaries, validation & git."""
        cfg = self.get(repo)
        root = cfg.root_path.expanduser().resolve()
        target = resolve_write_path(rel_path.strip().lstrip("/"), (root,))
        prepared = self._enforce_write_boundary(
            cfg, root, target, content, curate_authorized=curate_authorized
        )
        prior_text = (
            target.read_text(encoding="utf-8") if target.is_file() else None
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(prepared, encoding="utf-8")
        self._validate_and_postprocess(cfg, root, target, prior_text)
        rel_clean = str(target.relative_to(root))
        if not _is_git_repo(root):
            return f"📝 Wiki: {cfg.name}:{rel_clean} · saved"
        _run_cmd(root, ["git", "add", "-A"])
        status = _run_cmd(root, ["git", "status", "--porcelain"])
        if status:
            msg = message.strip() or f"wiki({cfg.name}): update {rel_clean}"
            _run_cmd(root, ["git", "commit", "-m", msg])
        sha = _run_cmd(root, ["git", "rev-parse", "--short", "HEAD"])
        return f"📝 Wiki: {cfg.name}:{rel_clean} · rev {sha}"


def distill_to_wiki(
    registry: WikiRegistry,
    *,
    repo: str,
    rel_path: str,
    title: str,
    body: str,
    sources: Sequence[str],
    message: str = "",
) -> str:
    """Query Backflow: distill an analysis answer into a draft/proposed card."""
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    cfg = registry.get(repo)
    src_lines = "\n".join(f"- {s}" for s in sources if s.strip()) or "- trace"
    md = (
        f"---\n"
        f"title: {title.strip()}\n"
        f"state: {cfg.default_state or 'draft'}\n"
        f"updated: {today}\n"
        f"---\n\n"
        f"# {title.strip()}\n\n"
        f"## Agent Context\n{body.strip()}\n\n"
        f"## Sources\n{src_lines}\n"
    )
    return registry.propose_or_write_sync(
        repo,
        rel_path,
        md,
        message=message or f"backflow: distill {title.strip()}",
        curate_authorized=False,
    )


def _collect_repo_links(
    files: Sequence[tuple[str, str]],
) -> set[str]:
    linked: set[str] = set()
    for _, text in files:
        for m in _WIKILINK_RE.findall(text):
            linked.add(m.strip().lower())
        for m in _MDLINK_RE.findall(text):
            linked.add(Path(m).stem.lower())
            linked.add(m.strip().lstrip("./").lower())
    return linked


def _lint_single_doc(
    cfg: WikiRepoConfig,
    rel: str,
    text: str,
    *,
    linked: set[str],
    cutoff: datetime,
    orphans: list[str],
    stale: list[str],
    backlog: list[str],
    titles: dict[str, list[str]],
) -> None:
    key = f"{cfg.name}:{rel}"
    stem_low = Path(rel).stem.lower()
    is_index = rel.lower() in {"readme.md", "index.md", "agents.md"}
    if not is_index and rel.lower() not in linked and stem_low not in linked:
        orphans.append(key)
    state, updated, title = _extract_meta(text)
    in_inbox = bool(
        cfg.default_write_dir
        and rel.startswith(cfg.default_write_dir.strip("/") + "/")
    )
    if state in {"draft", "proposed"} or in_inbox:
        backlog.append(key)
    if updated:
        dt = datetime.strptime(updated, "%Y-%m-%d").replace(tzinfo=UTC)
        if dt < cutoff:
            stale.append(key)
    if title:
        titles.setdefault(f"{cfg.name}:{title.lower()}", []).append(key)


def lint_wiki_repos(
    registry: WikiRegistry,
    *,
    stale_days: int = 60,
    now: datetime | None = None,
) -> WikiLintReport:
    """Weekly Wiki Lint: detect orphan, stale, conflicting & backlog pages."""
    ref_now = now or datetime.now(UTC)
    cutoff = ref_now - timedelta(days=stale_days)
    orphans: list[str] = []
    stale: list[str] = []
    backlog: list[str] = []
    titles: dict[str, list[str]] = {}
    for name in registry.names():
        cfg = registry.get(name)
        root = cfg.root_path.expanduser().resolve()
        if not root.is_dir():
            continue
        docs = [
            (
                str(p.relative_to(root)).replace("\\", "/"),
                p.read_text(encoding="utf-8", errors="ignore"),
            )
            for p in sorted(root.rglob("*.md"))
            if ".git" not in p.parts
        ]
        linked = _collect_repo_links(docs)
        for rel, text in docs:
            _lint_single_doc(
                cfg,
                rel,
                text,
                linked=linked,
                cutoff=cutoff,
                orphans=orphans,
                stale=stale,
                backlog=backlog,
                titles=titles,
            )
    conflicts = [
        f"{k} -> {', '.join(paths)}"
        for k, paths in sorted(titles.items())
        if len(paths) > 1
    ]
    return WikiLintReport(
        orphan_pages=tuple(orphans),
        stale_pages=tuple(stale),
        conflicting_titles=tuple(conflicts),
        inbox_backlog=tuple(backlog),
    )


WIKI_LOCATE_SPEC = ToolSpec(
    name="wiki_locate",
    description=(
        "Locate matching Wiki pages across configured repositories (returns "
        "compact metadata + H2 outlines; follow with wiki_read)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "repo": {"type": "string", "minLength": 1},
            "query": {"type": "string", "minLength": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20},
        },
        "required": ["repo", "query"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.PARALLEL,
    effect=ToolEffect.READ_ONLY,
)

WIKI_READ_SPEC = ToolSpec(
    name="wiki_read",
    description=(
        "Read a Wiki page by repo and relative path. Defaults to the "
        "'## Agent Context' section when present."
    ),
    parameters={
        "type": "object",
        "properties": {
            "repo": {"type": "string", "minLength": 1},
            "path": {"type": "string", "minLength": 1},
            "section": {"type": "string"},
        },
        "required": ["repo", "path"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.PARALLEL,
    effect=ToolEffect.READ_ONLY,
)

WIKI_PROPOSE_SPEC = ToolSpec(
    name="wiki_propose_or_write",
    description=(
        "Propose or write a Wiki page respecting repo draft/proposed rules, "
        "protected-path guards, validators, and Git commit receipts."
    ),
    parameters={
        "type": "object",
        "properties": {
            "repo": {"type": "string", "minLength": 1},
            "path": {"type": "string", "minLength": 1},
            "content": {"type": "string"},
            "message": {"type": "string"},
            "curate_authorized": {"type": "boolean"},
        },
        "required": ["repo", "path", "content"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    resources=("wiki_git_lock",),
    effect=ToolEffect.NON_IDEMPOTENT,
)


def register_wiki_registry_tools(
    runtime: NikaToolRuntime, registry: WikiRegistry
) -> None:
    """Register wiki_locate, wiki_read, and wiki_propose_or_write tools."""
    write_lock = asyncio.Lock()

    async def _locate(args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
        res = await asyncio.to_thread(
            registry.locate_sync,
            str(args["repo"]),
            str(args["query"]),
            limit=int(args.get("limit", 8)),
        )
        return Completed(res)

    async def _read(args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
        res = await asyncio.to_thread(
            registry.read_sync,
            str(args["repo"]),
            str(args["path"]),
            section=str(args.get("section", "")),
        )
        return Completed(res)

    async def _propose(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        ident = runtime.get_identity(ctx.session_id)
        if ident is not None and ident.kind == TaskKind.CONSULT:
            return Completed("Consult peer review is read-only", is_error=True)
        async with write_lock:
            receipt = await asyncio.to_thread(
                registry.propose_or_write_sync,
                str(args["repo"]),
                str(args["path"]),
                str(args["content"]),
                message=str(args.get("message", "")),
                curate_authorized=bool(args.get("curate_authorized", False)),
            )
        runtime.record_wiki_receipt(ctx.session_id, receipt)
        return Completed(receipt)

    runtime.register(WIKI_LOCATE_SPEC, _locate)
    runtime.register(WIKI_READ_SPEC, _read)
    runtime.register(WIKI_PROPOSE_SPEC, _propose)
