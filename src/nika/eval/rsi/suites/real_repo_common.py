"""Shared snapshot setup and deterministic command probes for real repos."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from ..repo_snapshot import (
    A4N_SRC,
    NIKA_SRC,
    POCKET_SRC,
    live_path_env,
    snapshot_git_head,
    snapshot_worktree,
)
from ..schema import ExecutionArtifacts, ProbeCheck


def run_cmd_probe(
    name: str,
    cmd: str,
    cwd: Path,
    *,
    weight: float = 15.0,
    timeout: float = 120.0,
    env_extra: Mapping[str, str] | None = None,
) -> ProbeCheck:
    """Run a real repo test/verification command as a critical L1 probe."""
    env = {**os.environ, **live_path_env(), "PYTHONDONTWRITEBYTECODE": "1"}
    if env_extra:
        env.update(env_extra)
    try:
        proc = subprocess.run(
            ["/bin/bash", "-c", cmd],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return ProbeCheck(
            name, False, True, weight, f"timeout after {timeout}s"
        )
    out = (proc.stdout + proc.stderr).strip().replace("\n", " | ")
    detail = f"rc={proc.returncode} {out[:360]}"
    return ProbeCheck(name, proc.returncode == 0, True, weight, detail)


def make_repo_setup(
    kind: str,
    actions: Sequence[Mapping[str, Any]],
    *,
    edits: Mapping[str, tuple[str, str]] | None = None,
    subdir: str = "repo",
) -> Callable[[Path], dict[str, str]]:
    """Build an isolated real-repo snapshot setup for peer_comm_live."""

    def _setup(ws: Path) -> dict[str, str]:
        dst = ws / subdir
        if kind == "pocket":
            snapshot_worktree(POCKET_SRC, dst, edits=edits)
        elif kind == "a4n":
            snapshot_worktree(A4N_SRC, dst, edits=edits)
        elif kind == "nika_head":
            snapshot_git_head(NIKA_SRC, dst, edits=edits)
        else:
            raise ValueError(f"unknown repo kind: {kind}")
        return {
            "hard_mode": "1",
            "workspace_subdir": subdir,
            "turn_timeout_seconds": "900",
            "comm_script_json": json.dumps(list(actions), ensure_ascii=False),
        }

    return _setup


def repo_all_turns(art: ExecutionArtifacts) -> list[dict[str, Any]]:
    return list(json.loads(art.setup_meta.get("comm_all_turns_json", "[]")))


def repo_turns_on(
    turns: Sequence[dict[str, Any]], tk: str, spec: str = ""
) -> list[dict[str, Any]]:
    return [
        t
        for t in turns
        if t["thread_key"] == tk and (not spec or t["specialist"] == spec)
    ]


def repo_wall(art: ExecutionArtifacts) -> float:
    return float(art.setup_meta.get("wall_seconds", "0") or 0.0)


def check_stale_cancelled(
    turns: Sequence[Mapping[str, Any]],
    *,
    name: str,
    prompt_prefix: str,
    file_suffix: str,
    weight: float,
    max_writers: int = 1,
) -> ProbeCheck:
    """Require exact stale prompts failed with zero writes and bounded writers."""
    stale = [
        t for t in turns if str(t["prompt"]).startswith(prompt_prefix)
    ]
    writers = [
        t
        for t in turns
        if any(str(f).endswith(file_suffix) for f in t["files_written"])
    ]
    ok = (
        bool(stale)
        and all(
            t["status"] == "failed" and not t["files_written"]
            for t in stale
        )
        and len(writers) <= max_writers
    )
    summary = [(t["status"], t["files_written"]) for t in stale]
    return ProbeCheck(
        name,
        ok,
        True,
        weight,
        f"stale={summary} writers={len(writers)}",
    )


def check_not_timed_out(
    art: ExecutionArtifacts, *, max_seconds: float = 900.0
) -> ProbeCheck:
    timed_out = art.setup_meta.get("timed_out", "")
    wall = repo_wall(art)
    ok = not timed_out and 0 < wall < max_seconds
    return ProbeCheck(
        "within_wall_budget",
        ok,
        True,
        5.0,
        f"timed_out={timed_out!r} wall={wall:.1f}s",
    )
