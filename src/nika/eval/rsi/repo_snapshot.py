"""Isolated real-repository snapshots for high-difficulty timed RSI cases."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tarfile
from collections.abc import Mapping
from pathlib import Path

_SKIP_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "dist",
        "build",
        ".next",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".local",
        ".worktrees",
        ".tower",
        ".ryugi",
        ".artideck",
        ".idea",
    }
)
_LINK_NAMES = frozenset({"node_modules", ".venv"})
_MAX_LINK_DEPTH = 3

POCKET_SRC = Path(
    os.environ.get(
        "NIKA_BENCH_POCKET_DIR",
        str(Path.home() / "Desktop" / "Projects" / "pocket"),
    )
)
A4N_SRC = Path(
    os.environ.get(
        "NIKA_BENCH_A4N_DIR",
        str(Path.home() / "Desktop" / "Projects" / "agent4novel"),
    )
)
NIKA_SRC = Path(
    os.environ.get(
        "NIKA_BENCH_NIKA_DIR", str(Path(__file__).resolve().parents[4])
    )
)


def live_path_env() -> dict[str, str]:
    """Return sanitized-friendly env exposing venv python and host node."""
    py_dir = str(Path(sys.executable).parent)
    host_path = os.environ.get("PATH", "/usr/bin:/bin")
    return {"PATH": f"{py_dir}:{host_path}"}


def _ignore_names(_dir: str, names: list[str]) -> set[str]:
    skipped: set[str] = set()
    for name in names:
        if (
            name in _SKIP_DIRS
            or name.endswith(".egg-info")
            or name == ".DS_Store"
            or (name.startswith(".env") and name != ".env.example")
        ):
            skipped.add(name)
    return skipped


def _discover_links(src: Path, current: Path, depth: int) -> list[Path]:
    if depth > _MAX_LINK_DEPTH:
        return []
    found: list[Path] = []
    for child in sorted(current.iterdir()):
        if not child.is_dir() or child.is_symlink():
            continue
        if child.name in _LINK_NAMES:
            found.append(child.relative_to(src))
        elif not _ignore_names(str(current), [child.name]):
            found.extend(_discover_links(src, child, depth + 1))
    return found


def _link_dependency_dirs(src: Path, dst: Path) -> None:
    for rel in _discover_links(src, src, 1):
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            target.symlink_to(src / rel, target_is_directory=True)


def apply_edits(root: Path, edits: Mapping[str, tuple[str, str]]) -> None:
    """Apply exact unique substring replacements; fail loudly on drift."""
    for rel, (old, new) in edits.items():
        path = root / rel
        if not path.is_file():
            raise FileNotFoundError(f"snapshot edit target missing: {rel}")
        text = path.read_text(encoding="utf-8")
        count = text.count(old)
        if count != 1:
            raise ValueError(f"{rel}: expected 1 match, got {count}")
        path.write_text(text.replace(old, new, 1), encoding="utf-8")


def snapshot_worktree(
    src: Path,
    dst: Path,
    *,
    edits: Mapping[str, tuple[str, str]] | None = None,
) -> Path:
    """Copy a working tree (including WIP) and symlink heavy dep dirs."""
    if not src.is_dir():
        raise FileNotFoundError(f"benchmark source repo missing: {src}")
    shutil.copytree(src, dst, ignore=_ignore_names, dirs_exist_ok=True)
    _link_dependency_dirs(src, dst)
    if edits:
        apply_edits(dst, edits)
    return dst


def snapshot_git_head(
    src: Path,
    dst: Path,
    *,
    edits: Mapping[str, tuple[str, str]] | None = None,
) -> Path:
    """Export committed HEAD via git archive and symlink local .venv."""
    dst.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "-C", str(src), "archive", "HEAD"],
        capture_output=True,
        timeout=60,
        check=True,
    )
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tar:
        tar.extractall(dst, filter="data")
    venv = src / ".venv"
    if venv.is_dir():
        (dst / ".venv").symlink_to(venv, target_is_directory=True)
    if edits:
        apply_edits(dst, edits)
    return dst
