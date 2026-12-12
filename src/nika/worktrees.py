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
import hashlib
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
_MAX_INCLUDE_FILES = 64
_GIT_TIMEOUT_S = 30.0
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


def _git(
    repo: Path, *args: str, extra_config: Sequence[str] = ()
) -> str:
    cmd = ["git"]
    for cfg in extra_config:
        cmd.extend(["-c", cfg])
    cmd.extend(args)
    proc = subprocess.run(
        cmd,
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=_GIT_TIMEOUT_S,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise WorktreeError(f"git {' '.join(args[:2])} failed: {detail}")
    # Preserve leading spaces (porcelain XY status starts with " M").
    return proc.stdout.rstrip("\r\n")


def _author_config(repo: Path) -> tuple[str, ...]:
    missing = False
    for key in ("user.name", "user.email"):
        probe = subprocess.run(
            ["git", "config", key],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
        if probe.returncode != 0 or not probe.stdout.strip():
            missing = True
    if not missing:
        return ()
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


def _include_candidates(repo: Path) -> list[Path]:
    raws = [".env"]
    manifest = repo / ".worktreeinclude"
    if manifest.is_file() and not manifest.is_symlink():
        try:
            if manifest.stat().st_size <= _MAX_INCLUDE_BYTES:
                raws.extend(
                    manifest.read_text(encoding="utf-8").splitlines()
                )
        except OSError:
            pass
    out: list[Path] = []
    for raw in raws:
        rel = _safe_include_rel(repo, raw)
        if rel is not None and rel not in out:
            out.append(rel)
        if len(out) >= _MAX_INCLUDE_FILES:
            break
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
        "主仓目录对 write/edit 只读拦截；改动不会自动合入主仓，交付时给主分身"
        "报告 worktree 路径，必要时用 worktree_ctl（status/apply/discard）"
        "查看、合入或清理。"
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
        self, thread_key: str, thread: ThreadRecord | None
    ) -> WorktreeInfo | None:
        repo = self._resolve_repo(thread)
        if repo is None:
            return None
        if repo is None:
            return None
        slug, digest = _slug_hash(thread_key, repo.name)
        wt_path = self._root / f"{slug}-{digest}"
        branch = f"nika/{slug}-{digest}"
        git_file = wt_path / ".git"
        if not git_file.exists():
            self._root.mkdir(parents=True, exist_ok=True)
            head = _git(repo, "rev-parse", "HEAD")
            branch_exists = (
                subprocess.run(
                    ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
                    cwd=repo,
                    check=False,
                    timeout=_GIT_TIMEOUT_S,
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
                return None
            if info is not None and session_id:
                self._by_session[session_id] = info
            return info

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
        info = self._ensure_sync(thread_key, thread)
        if info is None:
            return "当前会话未绑定 git 仓库，没有 coder worktree。"
        wt = info.path
        git_dir = Path(_git(wt, "rev-parse", "--git-dir")).resolve()
        head = _git(wt, "rev-parse", "HEAD")
        changes = _worktree_changes(wt, git_dir)
        counts = _git(
            wt, "rev-list", "--left-right", "--count", f"{info.base_commit}...HEAD"
        ).split()
        behind, ahead = (counts[0], counts[1]) if len(counts) == 2 else ("0", "0")
        lines = [
            f"worktree: {wt}",
            f"branch: {info.branch}",
            f"main_repo: {info.main_repo}",
            f"base: {info.base_commit[:12]} | head: {head[:12]} "
            f"(ahead {ahead}, behind {behind})",
        ]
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
        info = self._ensure_sync(thread_key, thread)
        if info is None:
            raise WorktreeError("当前会话未绑定 git 仓库，无法 apply worktree。")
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
        main_head = _git(main, "rev-parse", "HEAD")
        if main_head == info.base_commit:
            _git(main, "merge", "--ff-only", wt_head)
            return (
                f"已合入主仓（fast-forward）：commit {wt_head[:12]}，"
                f"{len(touched)} 个文件。worktree 保留在 {wt}。"
            )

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
            subprocess.run(
                ["git", "merge", "--abort"],
                cwd=main,
                capture_output=True,
                check=False,
                timeout=_GIT_TIMEOUT_S,
            )
            raise WorktreeError(
                f"合入主仓发生 git 冲突（{conflicted or '见详情'}），已中止并还原主仓：{exc}"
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
            subprocess.run(
                ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
                cwd=repo,
                check=False,
                timeout=_GIT_TIMEOUT_S,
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
    ) -> str:
        """Run status/apply/discard serialized per card."""
        async with self._lock(thread_key):
            if action == "status":
                return await asyncio.to_thread(
                    self._status_sync, thread_key, thread
                )
            if action == "apply":
                return await asyncio.to_thread(
                    self._apply_sync, thread_key, thread, message
                )
            if action == "discard":
                return await asyncio.to_thread(
                    self._discard_sync, thread_key, thread, force=force
                )
        raise ValueError(f"Unsupported worktree_ctl action '{action}'")


def register_worktree_tools(
    runtime: NikaToolRuntime,
    manager: WorktreeManager,
    thread_lookup: Callable[[str], Awaitable[ThreadRecord | None]] | None = None,
) -> None:
    """Register ``worktree_ctl`` for coder and main sessions."""
    if "worktree_ctl" in {spec.name for spec in runtime.catalog()}:
        return
    runtime.session_worktree = manager.session_info

    async def _handle(args: Mapping[str, Any], ctx: ToolContext) -> Completed:
        info = manager.session_info(ctx.session_id)
        thread = await thread_lookup(ctx.session_id) if thread_lookup else None
        thread_key = (
            str(args.get("thread_key") or "").strip()
            or (thread.thread_key if thread is not None else "")
            or (info.thread_key if info is not None else "")
        )
        if not thread_key:
            return Completed(
                "当前会话尚未绑定卡片 worktree，请传 thread_key。", is_error=True
            )
        if thread is None and info is not None and thread_key == info.thread_key:
            thread = ThreadRecord(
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
        try:
            result = await manager.control(
                str(args["action"]),
                thread_key=thread_key,
                thread=thread,
                message=str(args.get("message") or ""),
                force=bool(args.get("force", False)),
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
