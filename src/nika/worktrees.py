"""Per-card persistent git worktrees for coder isolation.

Spec / Ownership:
- Owns lazy creation/reuse of ``<home_dir>/worktrees/<slug>-<hash8>`` worktrees
  (branch ``nika/<slug>-<hash8>``) based at the main checkout's ``HEAD``.
- Symlinks ``.venv`` and copies ``.env`` / ``.worktreeinclude`` local config
  into the worktree with traversal, symlink, and size guards.
- Applies worktree changes back to the main checkout only when the touched
  target paths are clean; refuses to overwrite uncommitted user edits.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import logging
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolSpec,
)

from .contracts import SpecialistId
from .ledger_records import TaskRecord, ThreadRecord
from .tool_actions import ActionSchema, ActionSpec
from .tools import NikaToolRuntime

_MAX_INCLUDE_BYTES = 1024 * 1024
_MAX_INCLUDE_FILES = 32
_GIT_TIMEOUT_S = 30.0
_GIT_EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
logger = logging.getLogger(__name__)


class _NullAsyncLock:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_exc: object) -> None:
        return None


_NULL_LOCK = _NullAsyncLock()
_FALLBACK_AUTHOR = ("Nika Coder", "coder@nika.local")

WORKTREE_CTL_SPEC = ToolSpec(
    name="worktree_ctl",
    description="查看、合入或清理本卡 coder 的独立 git worktree（status/apply/discard）",
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["status", "apply", "discard"],
                "description": "status 查看状态，apply 合入主仓，discard 清理",
            },
            "thread_key": {
                "type": "string",
                "description": "目标卡片 thread_key（可选，默认取当前会话绑定的卡片）",
            },
            "message": {
                "type": "string",
                "description": "apply 时使用的 commit message（可选）",
            },
            "force": {
                "type": "boolean",
                "description": "仅 discard 使用：确认丢弃未提交/未合入改动时传 true",
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)

WORKTREE_CTL_ACTION_SCHEMA = ActionSchema(
    field="action",
    actions={
        "status": ActionSpec(
            properties={
                "thread_key": {
                    "type": "string",
                    "description": "目标卡片 thread_key（可选）",
                }
            }
        ),
        "apply": ActionSpec(
            properties={
                "thread_key": {
                    "type": "string",
                    "description": "目标卡片 thread_key（可选）",
                },
                "message": {
                    "type": "string",
                    "description": "apply 时使用的 commit message（可选）",
                },
            }
        ),
        "discard": ActionSpec(
            properties={
                "thread_key": {
                    "type": "string",
                    "description": "目标卡片 thread_key（可选）",
                },
                "force": {
                    "type": "boolean",
                    "description": "确认丢弃未提交/未合入改动时传 true",
                },
            }
        ),
    },
)


class WorktreeError(RuntimeError):
    """Raised when a git worktree operation cannot complete safely."""


@dataclass(frozen=True)
class WorktreeInfo:
    """Location and branch metadata for one card's coder worktree."""

    thread_key: str
    main_repo: Path
    path: Path
    branch: str
    base_commit: str


def write_bytes_atomic(
    target: Path, data: bytes, *, mode: int | None = None
) -> None:
    """Atomically write bytes via a sibling temp file + os.replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".nika_wt_", dir=target.parent)
    tmp_path = Path(tmp)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
    finally:
        tmp_path.unlink(missing_ok=True)


def _git_env() -> dict[str, str]:
    """Non-inheriting git env: blocks global/system config, hooks, and filters."""
    raw_path = os.environ.get("PATH") or "/usr/local/bin:/usr/bin:/bin"
    safe_parts = [
        part
        for part in raw_path.split(os.pathsep)
        if Path(part).is_absolute() and ".." not in Path(part).parts
    ]
    return {
        "PATH": os.pathsep.join(safe_parts) or "/usr/bin:/bin",
        "HOME": os.environ.get("HOME") or str(Path.home()),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_COUNT": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ATTR_SOURCE": _GIT_EMPTY_TREE,
        "GIT_SSH_COMMAND": "",
        "GIT_PAGER": "cat",
        "PAGER": "cat",
    }


def _git_run(
    repo: Path, *args: str, extra_config: Sequence[str] = ()
) -> subprocess.CompletedProcess[str]:
    cmd = ["git", "-c", "core.hooksPath=/dev/null"]
    for cfg in extra_config:
        cmd.extend(["-c", cfg])
    cmd.extend(args)
    return subprocess.run(
        cmd,
        cwd=repo,
        env=_git_env(),
        capture_output=True,
        text=True,
        timeout=_GIT_TIMEOUT_S,
        check=False,
    )


def _git(
    repo: Path, *args: str, extra_config: Sequence[str] = ()
) -> str:
    proc = _git_run(repo, *args, extra_config=extra_config)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise WorktreeError(f"git {' '.join(args[:2])} failed: {detail}")
    # Preserve leading spaces (porcelain XY status starts with " M").
    return proc.stdout.rstrip("\r\n")


def _author_config(repo: Path) -> tuple[str, ...]:
    """Use repo-local author if configured, else Nika's fallback identity."""
    name = _git_run(repo, "config", "--local", "user.name").stdout.strip()
    email = _git_run(repo, "config", "--local", "user.email").stdout.strip()
    if name and email:
        return (f"user.name={name}", f"user.email={email}")
    return (
        f"user.name={_FALLBACK_AUTHOR[0]}",
        f"user.email={_FALLBACK_AUTHOR[1]}",
    )


def _slug_hash(thread_key: str, repo_name: str = "") -> tuple[str, str]:
    digest = hashlib.sha256(thread_key.encode("utf-8")).hexdigest()[:8]
    raw = (repo_name or "card").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")[:32].strip("-")
    return slug or "card", digest


def _is_within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _safe_include_rel(repo: Path, raw: str) -> Path | None:
    rel = raw.strip()
    if not rel or rel.startswith("#"):
        return None
    cand = Path(rel)
    if cand.is_absolute() or ".." in cand.parts:
        return None
    if any(part == ".git" for part in cand.parts):
        return None
    cur = repo
    for part in cand.parts:
        cur = cur / part
        if cur.is_symlink():
            return None
    try:
        resolved = (repo / cand).resolve()
    except OSError:
        return None
    if not _is_within(resolved, repo) or not resolved.is_file():
        return None
    return cand


def _tracked_paths(repo: Path) -> set[str]:
    raw = _git(repo, "ls-files", "-z")
    return {p for p in raw.split("\0") if p}


def _glob_repo_files(repo: Path, pat: str) -> list[Path]:
    matches: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(repo):
        dirnames[:] = [
            d for d in dirnames if d not in (".git", ".venv", "node_modules")
        ]
        rel_dir = Path(dirpath).relative_to(repo)
        for name in filenames:
            rel_file = (rel_dir / name).as_posix()
            if fnmatch.fnmatch(rel_file, pat):
                matches.append(Path(rel_file))
                if len(matches) >= _MAX_INCLUDE_FILES:
                    return sorted(matches)
    return sorted(matches)


def _expand_include_pattern(
    repo: Path, pattern: str, tracked: set[str]
) -> list[Path]:
    pat = pattern.strip()
    if (
        not pat
        or pat.startswith("#")
        or pat.startswith("/")
        or ".." in Path(pat).parts
        or ".git" in Path(pat).parts
    ):
        return []
    matches = (
        _glob_repo_files(repo, pat)
        if any(ch in pat for ch in "*?[")
        else [Path(pat)]
    )
    out: list[Path] = []
    for cand in matches:
        rel_str = cand.as_posix()
        if rel_str in tracked:
            continue
        safe_rel = _safe_include_rel(repo, rel_str)
        if safe_rel is not None:
            out.append(safe_rel)
    return out


def _include_candidates(repo: Path) -> list[Path]:
    patterns = [".env", ".env.*"]
    manifest = repo / ".worktreeinclude"
    if manifest.is_file() and not manifest.is_symlink():
        try:
            if manifest.stat().st_size <= _MAX_INCLUDE_BYTES:
                patterns.extend(
                    manifest.read_text(encoding="utf-8").splitlines()
                )
        except OSError as exc:
            logger.debug("Skipping unreadable .worktreeinclude: %s", exc)
    try:
        tracked = _tracked_paths(repo)
    except (WorktreeError, OSError, subprocess.TimeoutExpired):
        tracked = set()
    out: list[Path] = []
    for pat in patterns:
        for rel in _expand_include_pattern(repo, pat, tracked):
            if rel not in out:
                out.append(rel)
            if len(out) >= _MAX_INCLUDE_FILES:
                return out
    return out


def _bootstrap_worktree(repo: Path, wt: Path, git_dir: Path) -> None:
    created: list[str] = []
    venv_src = repo / ".venv"
    venv_dst = wt / ".venv"
    if (
        venv_src.is_dir()
        and not venv_dst.exists()
        and not venv_dst.is_symlink()
    ):
        venv_dst.symlink_to(venv_src)
        created.append(".venv")
    for rel in _include_candidates(repo):
        src = repo / rel
        dst = wt / rel
        try:
            if dst.exists() or dst.is_symlink():
                continue
            if src.stat().st_size > _MAX_INCLUDE_BYTES:
                continue
            data = src.read_bytes()
            mode = stat.S_IMODE(src.stat().st_mode)
        except OSError:
            continue
        write_bytes_atomic(dst, data, mode=mode)
        created.append(rel.as_posix())
    marker = git_dir / "nika-bootstrap"
    if not marker.exists():
        write_bytes_atomic(
            marker, ("\n".join(created) + "\n").encode("utf-8")
        )


def _bootstrap_paths(git_dir: Path) -> set[str]:
    marker = git_dir / "nika-bootstrap"
    try:
        return {
            line.strip()
            for line in marker.read_text(encoding="utf-8").splitlines()
            if line.strip()
        }
    except OSError:
        return set()


def _parse_porcelain_z(raw: str) -> list[tuple[str, str]]:
    """Parse ``git status --porcelain -z`` into (status, relpath) pairs."""
    tokens = raw.split("\0")
    out: list[tuple[str, str]] = []
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if len(entry) < 4:
            continue
        xy = entry[:2]
        path = entry[3:]
        if "R" in xy or "C" in xy:
            if idx < len(tokens):
                idx += 1
        if xy != "!!":
            out.append((xy, path))
    return out


def _worktree_changes(wt: Path, git_dir: Path) -> list[tuple[str, str]]:
    bootstrap = _bootstrap_paths(git_dir)
    raw = _git(wt, "status", "--porcelain", "-z", "--untracked-files=all")
    return [
        (xy, p)
        for xy, p in _parse_porcelain_z(raw)
        if p not in bootstrap
    ]


def format_worktree_context(info: WorktreeInfo) -> str:
    """Render the per-turn [WorktreeContext] block for coder."""
    return (
        "[WorktreeContext]\n"
        f"worktree: {info.path}\n"
        f"branch: {info.branch}\n"
        f"base_commit: {info.base_commit[:12]}\n"
        f"main_repo: {info.main_repo}\n"
        "本卡 coder 在独立 git worktree 中隔离工作：write/edit 请写 worktree 内"
        "文件（相对路径默认落在 worktree），bash 空 cwd 默认在 worktree 执行。"
        "主仓目录对 write/edit 只读拦截；改动不会自动合入主仓，可用 "
        "worktree_ctl(status) 查看状态，交付时报告 worktree 路径与分支；"
        "apply 合回主仓或 discard 清理由 main/用户在任务结束后执行。"
    )


class WorktreeManager:
    """Manage per-card coder worktrees and safe apply/discard operations."""

    def __init__(
        self, home_dir: Path, *, workspace_roots: Sequence[Path] = ()
    ) -> None:
        self._root = Path(home_dir).expanduser().resolve() / "worktrees"
        self._workspace_roots = tuple(
            Path(r).expanduser().resolve() for r in workspace_roots
        )
        self._by_session: dict[str, WorktreeInfo] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def session_info(self, session_id: str) -> WorktreeInfo | None:
        """Return the bound worktree info for a running session, if any."""
        return self._by_session.get(session_id)

    def path_for_session(self, session_id: str) -> Path | None:
        """Return the bound worktree path for a running session, if any."""
        info = self._by_session.get(session_id)
        return info.path if info is not None else None

    def _lock(self, thread_key: str) -> asyncio.Lock:
        lock = self._locks.get(thread_key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[thread_key] = lock
        return lock

    def _resolve_repo(self, thread: ThreadRecord | None) -> Path | None:
        raw_ws = (thread.workspace or "").strip() if thread is not None else ""
        if not raw_ws:
            return None
        if not Path(raw_ws).expanduser().is_absolute() and self._workspace_roots:
            from .workspace_browser import (
                WorkspaceUnavailable,
                resolve_effective_root,
            )

            eff = resolve_effective_root(self._workspace_roots, raw_ws)
            if isinstance(eff, WorkspaceUnavailable):
                return None
            ws = eff.root_path
        else:
            ws = Path(raw_ws).expanduser().resolve()
        if self._workspace_roots and not any(
            _is_within(ws, r) for r in self._workspace_roots
        ):
            return None
        if not ws.is_dir():
            return None
        try:
            top = _git(ws, "rev-parse", "--show-toplevel")
            bare = _git(ws, "rev-parse", "--is-bare-repository")
        except (WorktreeError, OSError, subprocess.TimeoutExpired):
            return None
        if not top or bare == "true":
            return None
        resolved = Path(top).resolve()
        if _is_within(resolved, self._root):
            return None
        return resolved

    def _ensure_sync(
        self, thread_key: str, thread: ThreadRecord | None, *, create: bool = True
    ) -> WorktreeInfo | None:
        repo = self._resolve_repo(thread)
        if repo is None:
            return None
        slug, digest = _slug_hash(thread_key, repo.name)
        wt_path = self._root / f"{slug}-{digest}"
        branch = f"nika/{slug}-{digest}"
        git_file = wt_path / ".git"
        if not git_file.exists():
            if not create:
                return None
            self._root.mkdir(parents=True, exist_ok=True)
            head = _git(repo, "rev-parse", "HEAD")
            branch_exists = (
                _git_run(
                    repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"
                ).returncode
                == 0
            )
            if branch_exists:
                _git(repo, "worktree", "add", str(wt_path), branch)
            else:
                _git(repo, "worktree", "add", "-b", branch, str(wt_path), head)
            git_dir = Path(
                _git(wt_path, "rev-parse", "--git-dir")
            ).resolve()
            base_marker = git_dir / "nika-base"
            if not base_marker.exists():
                write_bytes_atomic(base_marker, head.encode("utf-8"))
        else:
            git_dir = Path(
                _git(wt_path, "rev-parse", "--git-dir")
            ).resolve()
            try:
                head = (git_dir / "nika-base").read_text(encoding="utf-8").strip()
            except OSError:
                head = _git(wt_path, "rev-parse", "HEAD")
        _bootstrap_worktree(repo, wt_path, git_dir)
        return WorktreeInfo(
            thread_key=thread_key,
            main_repo=repo,
            path=wt_path,
            branch=branch,
            base_commit=head,
        )

    @property
    def root(self) -> Path:
        return self._root

    async def ensure(
        self,
        thread_key: str,
        thread: ThreadRecord | None,
        *,
        session_id: str = "",
    ) -> WorktreeInfo | None:
        """Lazily create or reuse the persistent worktree for one card."""
        async with self._lock(thread_key):
            try:
                info = await asyncio.to_thread(self._ensure_sync, thread_key, thread)
            except (WorktreeError, OSError, subprocess.TimeoutExpired):
                if session_id:
                    self._by_session.pop(session_id, None)
                return None
            if session_id:
                if info is not None:
                    self._by_session[session_id] = info
                else:
                    self._by_session.pop(session_id, None)
            return info

    def _peek_sync(
        self, thread_key: str, thread: ThreadRecord | None
    ) -> WorktreeInfo | None:
        repo = self._resolve_repo(thread)
        if repo is None:
            return None
        slug, digest = _slug_hash(thread_key, repo.name)
        wt_path = self._root / f"{slug}-{digest}"
        if not (wt_path / ".git").exists():
            return None
        branch = f"nika/{slug}-{digest}"
        try:
            git_dir = Path(_git(wt_path, "rev-parse", "--git-dir")).resolve()
            base = (git_dir / "nika-base").read_text(encoding="utf-8").strip()
        except (OSError, WorktreeError, subprocess.TimeoutExpired):
            base = ""
        if not base:
            try:
                base = _git(wt_path, "rev-parse", "HEAD")
            except (WorktreeError, subprocess.TimeoutExpired):
                base = ""
        return WorktreeInfo(
            thread_key=thread_key,
            main_repo=repo,
            path=wt_path,
            branch=branch,
            base_commit=base,
        )

    async def info_for_thread(
        self, thread_key: str, thread: ThreadRecord | None
    ) -> WorktreeInfo | None:
        """Return existing worktree info without creating or mutating anything."""
        if not thread_key:
            return None
        return await asyncio.to_thread(self._peek_sync, thread_key, thread)

    async def ensure_for_turn(
        self, task: TaskRecord, thread: ThreadRecord | None
    ) -> WorktreeInfo | None:
        """Lazily create or reuse the worktree for a coder turn."""
        return await self.ensure(
            task.thread_key, thread, session_id=task.session_id
        )

    def _status_sync(
        self, thread_key: str, thread: ThreadRecord | None
    ) -> str:
        info = self._ensure_sync(thread_key, thread, create=False)
        if info is None:
            return "当前卡片尚未创建 coder worktree（首次 coder 任务运行时自动创建）。"
        wt = info.path
        git_dir = Path(_git(wt, "rev-parse", "--git-dir")).resolve()
        head = _git(wt, "rev-parse", "HEAD")
        changes = _worktree_changes(wt, git_dir)
        counts = _git(
            wt, "rev-list", "--left-right", "--count", f"{info.base_commit}...HEAD"
        ).split()
        behind, ahead = (counts[0], counts[1]) if len(counts) == 2 else ("0", "0")
        diffstat = _git(wt, "diff", "--stat", info.base_commit)
        lines = [
            f"worktree: {wt}",
            f"branch: {info.branch}",
            f"main_repo: {info.main_repo}",
            f"base: {info.base_commit[:12]} | head: {head[:12]} "
            f"(ahead {ahead}, behind {behind})",
        ]
        if diffstat:
            lines.append(f"diffstat vs base:\n{diffstat}")
        if changes:
            lines.append(f"changed_files ({len(changes)}):")
            lines.extend(f"  {xy.strip() or '?':>2} {p}" for xy, p in changes[:30])
            if len(changes) > 30:
                lines.append(f"  … 另有 {len(changes) - 30} 个文件")
        elif ahead != "0":
            lines.append("工作区干净，分支已有未合入主仓的提交。")
        else:
            lines.append("工作区干净，与 base 一致，无待合入改动。")
        return "\n".join(lines)

    def _diverged_sync(self, info: WorktreeInfo) -> bool:
        try:
            if _git(info.path, "rev-parse", "HEAD") != info.base_commit:
                return True
            git_dir = Path(
                _git(info.path, "rev-parse", "--git-dir")
            ).resolve()
            return bool(_worktree_changes(info.path, git_dir))
        except (WorktreeError, OSError, subprocess.TimeoutExpired):
            return False

    async def receipt_for_session(self, session_id: str) -> str:
        """Return a compact [worktree: ...] receipt if the worktree diverged."""
        info = self._by_session.get(session_id)
        if info is None or not info.path.exists():
            return ""
        if not await asyncio.to_thread(self._diverged_sync, info):
            return ""
        return f"[worktree: branch={info.branch} path={info.path}]"

    def _commit_worktree_sync(
        self, info: WorktreeInfo, message: str
    ) -> tuple[int, bool]:
        """Commit any uncommitted worktree edits onto its branch."""
        wt = info.path
        git_dir = Path(_git(wt, "rev-parse", "--git-dir")).resolve()
        changes = _worktree_changes(wt, git_dir)
        committed_now = False
        if changes:
            paths = [p for _, p in changes]
            untracked = [p for xy, p in changes if xy == "??"]
            if untracked:
                _git(wt, "add", "-N", "--", *untracked)
            _git(
                wt,
                "commit",
                "--only",
                "-m",
                message,
                "--",
                *paths,
                extra_config=_author_config(wt),
            )
            committed_now = True
        head = _git(wt, "rev-parse", "HEAD")
        if head == info.base_commit:
            return 0, committed_now
        names = _git(
            wt, "diff", "--name-only", "-z", f"{info.base_commit}..HEAD"
        ).split("\0")
        return len([n for n in names if n]), committed_now

    def _apply_sync(
        self, thread_key: str, thread: ThreadRecord | None, message: str
    ) -> str:
        info = self._ensure_sync(thread_key, thread, create=False)
        if info is None:
            raise WorktreeError("当前卡片尚未创建 coder worktree，无改动可合入。")
        wt = info.path
        main = info.main_repo
        msg = message.strip() or f"nika(coder): apply worktree {info.branch}"
        count, _ = self._commit_worktree_sync(info, msg)
        if count == 0:
            return "worktree 当前没有待合入主仓的改动。"
        wt_head = _git(wt, "rev-parse", "HEAD")
        touched = [
            p
            for p in _git(
                wt, "diff", "--name-only", "-z", f"{info.base_commit}..{wt_head}"
            ).split("\0")
            if p
        ]
        main_status = _parse_porcelain_z(
            _git(main, "status", "--porcelain", "-z", "--untracked-files=all")
        )
        dirty_main = {p for _, p in main_status}
        conflicts = [p for p in touched if p in dirty_main]
        for _, dirty in main_status:
            dirty_parts = Path(dirty).parts
            for rel in touched:
                rel_parts = Path(rel).parts
                if rel_parts[: len(dirty_parts)] == dirty_parts or dirty_parts[
                    : len(rel_parts)
                ] == rel_parts:
                    if rel not in conflicts:
                        conflicts.append(rel)
        if conflicts:
            listed = ", ".join(sorted(set(conflicts))[:10])
            raise WorktreeError(
                f"主仓以下文件有未提交改动，与 worktree 改动冲突，已中止合入："
                f"{listed}。请先提交或还原主仓这些文件。"
            )

        if _git(main, "diff", "--cached", "--name-only"):
            raise WorktreeError(
                "主仓暂存区（index）有已 staged 的改动，为避免混入本次合入已中止；"
                "请先提交或 unstage 主仓改动。"
            )
        main_git_dir = Path(_git(main, "rev-parse", "--git-dir")).resolve()
        if (main_git_dir / "MERGE_HEAD").exists():
            raise WorktreeError(
                "主仓当前有未完成的合并（MERGE_HEAD 存在），请先处理完主仓合并再 apply。"
            )
        main_head = _git(main, "rev-parse", "HEAD")
        fast_forward = main_head == info.base_commit
        if fast_forward:
            _git(main, "merge", "--ff-only", wt_head)
        else:
            try:
                _git(
                    main,
                    "merge",
                    "--no-edit",
                    wt_head,
                    extra_config=_author_config(main),
                )
            except WorktreeError as exc:
                conflicted = _git(main, "diff", "--name-only", "--diff-filter=U")
                _git_run(main, "merge", "--abort")
                raise WorktreeError(
                    f"合入主仓发生 git 冲突（{conflicted or '见详情'}），"
                    f"已中止并还原主仓：{exc}"
                ) from exc
        new_main_head = _git(main, "rev-parse", "HEAD")
        _git(wt, "merge", "--ff-only", new_main_head)
        git_dir = Path(_git(wt, "rev-parse", "--git-dir")).resolve()
        write_bytes_atomic(
            git_dir / "nika-base", new_main_head.encode("utf-8")
        )
        for sid, bound in tuple(self._by_session.items()):
            if bound.path == wt:
                self._by_session[sid] = WorktreeInfo(
                    thread_key=bound.thread_key,
                    main_repo=main,
                    path=wt,
                    branch=bound.branch,
                    base_commit=new_main_head,
                )
        if fast_forward:
            return (
                f"已合入主仓（fast-forward）：commit {new_main_head[:12]}，"
                f"{len(touched)} 个文件。worktree 保留在 {wt}。"
            )
        return (
            f"已合入主仓：commit {new_main_head[:12]}，{len(touched)} 个文件"
            f"（分支 {info.branch} 已同步）。"
        )

    def _discard_sync(
        self, thread_key: str, thread: ThreadRecord | None, *, force: bool = False
    ) -> str:
        repo = self._resolve_repo(thread)
        if repo is None:
            raise WorktreeError("无法定位主仓，未清理 worktree。")
        slug, digest = _slug_hash(thread_key, repo.name)
        wt_path = self._root / f"{slug}-{digest}"
        branch = f"nika/{slug}-{digest}"
        if wt_path.parent != self._root or not wt_path.name.endswith(digest):
            raise WorktreeError("Refusing to discard unexpected path")
        if wt_path.exists() and not force:
            git_dir = Path(_git(wt_path, "rev-parse", "--git-dir")).resolve()
            changes = _worktree_changes(wt_path, git_dir)
            main_head = _git(repo, "rev-parse", "HEAD")
            ahead = _git(wt_path, "rev-list", "--count", f"{main_head}..HEAD")
            if changes or ahead != "0":
                raise WorktreeError(
                    "worktree 仍有未提交改动或未合入主仓的提交；"
                    "请先 apply 合回，或确认放弃后传 force=true。"
                )
        for sid, bound in tuple(self._by_session.items()):
            if bound.path == wt_path:
                self._by_session.pop(sid, None)
        removed = False
        if wt_path.exists() or wt_path.is_symlink():
            _git(repo, "worktree", "remove", "--force", str(wt_path))
            removed = True
        else:
            _git(repo, "worktree", "prune")
        branch_gone = (
            _git_run(
                repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"
            ).returncode
            != 0
        )
        if not branch_gone:
            _git(repo, "branch", "-D", branch)
            removed = True
        if not removed:
            return "当前没有需要清理的 worktree。"
        return f"已清理 worktree {wt_path} 与分支 {branch}。"

    async def control(
        self,
        action: str,
        *,
        thread_key: str,
        thread: ThreadRecord | None,
        message: str = "",
        force: bool = False,
        busy_check: Callable[[str], Awaitable[bool]] | None = None,
    ) -> str:
        """Run status/apply/discard serialized per card."""
        async with self._lock(thread_key):
            if action in ("apply", "discard") and busy_check is not None:
                if await busy_check(thread_key):
                    raise WorktreeError(
                        "本卡 coder 正在执行任务，请等任务结束或停止后再操作 worktree。"
                    )
            if action == "status":
                return await asyncio.to_thread(
                    self._status_sync, thread_key, thread
                )
            repo = self._resolve_repo(thread)
            repo_guard = (
                self._lock(f"repo:{repo}") if repo is not None else _NULL_LOCK
            )
            async with repo_guard:
                if action == "apply":
                    return await asyncio.to_thread(
                        self._apply_sync, thread_key, thread, message
                    )
                if action == "discard":
                    return await asyncio.to_thread(
                        self._discard_sync, thread_key, thread, force=force
                    )
        raise ValueError(f"Unsupported worktree_ctl action '{action}'")


def _fallback_thread(info: WorktreeInfo) -> ThreadRecord:
    return ThreadRecord(
        thread_key=info.thread_key,
        source="web",
        workspace=str(info.main_repo),
        active_task_id=None,
        last_session_id=None,
        last_specialist=None,
        last_task_id=None,
        archived_at=None,
        dreamed_at=None,
        exported_at=None,
        purged_at=None,
        last_output_seq=0,
        updated_at="",
    )


def register_worktree_tools(
    runtime: NikaToolRuntime,
    manager: WorktreeManager,
    *,
    thread_by_key: Callable[[str], Awaitable[ThreadRecord | None]] | None = None,
    session_thread_key: Callable[[str], Awaitable[str]] | None = None,
    busy_check: Callable[[str], Awaitable[bool]] | None = None,
) -> None:
    """Register ``worktree_ctl`` for coder and main sessions."""
    if "worktree_ctl" in {spec.name for spec in runtime.catalog()}:
        return
    runtime.session_worktree = manager.session_info

    async def _resolve_target(
        session_id: str, raw_thread_key: str
    ) -> tuple[str, ThreadRecord | None] | Completed:
        ident = runtime.get_identity(session_id)
        is_main = ident is not None and ident.specialist == SpecialistId.MAIN
        info = manager.session_info(session_id)
        caller_tk = (
            await session_thread_key(session_id) if session_thread_key else ""
        )
        own_tk = caller_tk or (info.thread_key if info is not None else "")
        if raw_thread_key and not is_main and own_tk and raw_thread_key != own_tk:
            return Completed(
                "coder 只能操作本卡片的 worktree，禁止跨卡片操作。", is_error=True
            )
        thread_key = raw_thread_key if (is_main and raw_thread_key) else (
            own_tk or raw_thread_key
        )
        if not thread_key:
            return Completed(
                "当前会话尚未绑定卡片 worktree，请传 thread_key。", is_error=True
            )
        thread = await thread_by_key(thread_key) if thread_by_key else None
        if (
            (thread is None or not thread.workspace)
            and info is not None
            and thread_key == info.thread_key
        ):
            thread = _fallback_thread(info)
        return thread_key, thread

    async def _handle(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        target = await _resolve_target(
            ctx.session_id, str(args.get("thread_key") or "").strip()
        )
        if isinstance(target, Completed):
            return target
        thread_key, thread = target
        try:
            result = await manager.control(
                str(args["action"]),
                thread_key=thread_key,
                thread=thread,
                message=str(args.get("message") or ""),
                force=bool(args.get("force", False)),
                busy_check=busy_check,
            )
        except WorktreeError as exc:
            return Completed(str(exc), is_error=True)
        return Completed(result)

    runtime.register(
        WORKTREE_CTL_SPEC,
        _handle,
        roles=[SpecialistId.CODER.value, SpecialistId.MAIN.value],
        actions=WORKTREE_CTL_ACTION_SCHEMA,
    )
    runtime.pin_role("worktree_ctl", "coder")
    runtime.pin_role("worktree_ctl", "main")
