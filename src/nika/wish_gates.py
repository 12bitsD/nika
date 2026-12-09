"""Deterministic recon, non-short-circuiting verify_gate, and shard tools.

Spec / Ownership:
- Zero-LLM Stage 0 recon (`numbered_source`, `bits_report_text`).
- Unified non-short-circuiting `verify_gate` tool running `ruff --fix`,
  `pytest`, `ruff check`, `mypy`, and `bits style check` in one call.
- Ephemeral `/wish` worker `ToolRegistry` with atomic `batch_edit` and
  per-shard disjoint write-path airlock.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nextloop import (
    Completed,
    ToolContext,
    ToolEffect,
    ToolExecutionMode,
    ToolRegistry,
    ToolSpec,
)

from .workspace import (
    BATCH_EDIT_SPEC,
    EDIT_SPEC,
    GREP_SPEC,
    WRITE_SPEC,
    _apply_edit,
    _run_grep_sync,
    apply_batch_edit,
    resolve_read_path,
    resolve_write_path,
)

_BITS_TOML = "bits.toml"
_CMD_TIMEOUT_S = 180.0
_MAX_SNIPPET_CHARS = 1200

VERIFY_GATE_SPEC = ToolSpec(
    name="verify_gate",
    description=(
        "非短路聚合门禁：先自动 ruff --fix，再一次跑完 pytest/ruff/mypy/bits "
        "并汇总全部报错"
    ),
    parameters={
        "type": "object",
        "properties": {
            "files": {
                "type": "array",
                "items": {"type": "string"},
                "description": "要检查的源码相对路径列表",
            },
            "test_files": {
                "type": "array",
                "items": {"type": "string"},
                "description": "要运行的测试相对路径列表（可选）",
            },
        },
        "required": ["files"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)

_WISH_READ_SPEC = ToolSpec(
    name="read",
    description="按行号读取工作区文件（最多 400 行）",
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "minLength": 1},
            "start_line": {"type": "integer"},
            "end_line": {"type": "integer"},
        },
        "required": ["path"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.PARALLEL,
    effect=ToolEffect.READ_ONLY,
)

_WISH_BASH_SPEC = ToolSpec(
    name="bash",
    description="在目标工作区运行单次批处理验证或 PoC 脚本",
    parameters={
        "type": "object",
        "properties": {"command": {"type": "string", "minLength": 1}},
        "required": ["command"],
        "additionalProperties": False,
    },
    mode=ToolExecutionMode.EXCLUSIVE,
    effect=ToolEffect.NON_IDEMPOTENT,
)


@dataclass(frozen=True)
class GateReport:
    """Non-short-circuiting deterministic verification summary."""

    passed: bool
    failures: tuple[str, ...]
    summary: str


@dataclass(frozen=True)
class WishToolScope:
    """Isolation capabilities granted to one ephemeral `/wish` worker."""

    allow_write: bool = False
    allow_bash: bool = False
    allowed_write_paths: frozenset[Path] | None = None
    worker_tag: str = "wish"


def numbered_source(root: Path, rel_path: str, *, max_lines: int = 800) -> str:
    """Format a workspace file with 1-indexed `L<n>:` line numbers."""
    target = resolve_read_path(rel_path, (root,))
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    shown = lines[:max_lines]
    body = "\n".join(f"L{idx}: {ln}" for idx, ln in enumerate(shown, 1))
    suffix = (
        f"\n... (truncated {len(lines) - max_lines} lines)"
        if len(lines) > max_lines
        else ""
    )
    return f"### File: `{rel_path}` ({len(lines)} lines)\n{body}{suffix}"


def _bin_path(root: Path, name: str) -> str | None:
    venv_bin = Path(sys.executable).parent / name
    if venv_bin.is_file():
        return str(venv_bin)
    local_venv = root / ".venv" / "bin" / name
    if local_venv.is_file():
        return str(local_venv)
    return shutil.which(name)


def _tool_env(root: Path) -> dict[str, str]:
    py_paths: list[str] = []
    src_dir = root / "src"
    if src_dir.is_dir() and not (src_dir / "__init__.py").is_file():
        py_paths.append(str(src_dir))
    py_paths.append(str(root))
    home = Path.home()
    bin_dirs = [
        str(Path(sys.executable).parent),
        str(root / ".venv" / "bin"),
        str(home / ".local" / "bin"),
        str(home / ".cargo" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    return {
        "PATH": os.pathsep.join(bin_dirs),
        "HOME": str(home),
        "TMPDIR": tempfile.gettempdir(),
        "LANG": "en_US.UTF-8",
        "PYTHONPATH": os.pathsep.join(py_paths),
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def _run_tool_cmd(root: Path, cmd: Sequence[str]) -> tuple[int, str]:
    proc = subprocess.run(
        list(cmd),
        cwd=root,
        env=_tool_env(root),
        check=False,
        capture_output=True,
        text=True,
        timeout=_CMD_TIMEOUT_S,
    )
    return proc.returncode, (proc.stdout + "\n" + proc.stderr).strip()


def bits_report_text(root: Path, rel_path: str) -> str:
    """Return `bits style check` output for one file when configured."""
    bits_bin = _bin_path(root, "bits")
    cfg = root / _BITS_TOML
    if bits_bin is None or not cfg.is_file():
        return ""
    _, out = _run_tool_cmd(
        root, [bits_bin, "style", "check", "--config", str(cfg), rel_path]
    )
    return out[-_MAX_SNIPPET_CHARS:]


def _gate_cache_dir(root: Path, worker_tag: str) -> str:
    digest = hashlib.sha256(f"{root}:{worker_tag}".encode()).hexdigest()[:12]
    return str(Path(tempfile.gettempdir()) / f"nika_wish_mypy_{digest}")


def _check_ruff(root: Path, targets: Sequence[str]) -> str | None:
    ruff_bin = _bin_path(root, "ruff")
    if not ruff_bin or not targets:
        return None
    _run_tool_cmd(root, [ruff_bin, "check", "--fix", *targets])
    rc, out = _run_tool_cmd(root, [ruff_bin, "check", *targets])
    return f"RUFF:\n{out[-_MAX_SNIPPET_CHARS:]}" if rc != 0 else None


def _check_pytest(root: Path, test_files: Sequence[str]) -> str | None:
    pytest_bin = _bin_path(root, "pytest")
    if not pytest_bin:
        return None
    has_tests = (root / "tests").is_dir()
    targets = list(test_files) or (["tests"] if has_tests else [])
    if not targets:
        return None
    rc, out = _run_tool_cmd(
        root, [pytest_bin, "-p", "no:cacheprovider", "-q", *targets]
    )
    return f"PYTEST:\n{out[-_MAX_SNIPPET_CHARS:]}" if rc != 0 else None


def _check_mypy(
    root: Path, targets: Sequence[str], *, worker_tag: str
) -> str | None:
    mypy_bin = _bin_path(root, "mypy")
    if not mypy_bin or not targets:
        return None
    cache = _gate_cache_dir(root, worker_tag)
    rc, out = _run_tool_cmd(root, [mypy_bin, f"--cache-dir={cache}", *targets])
    return f"MYPY:\n{out[-_MAX_SNIPPET_CHARS:]}" if rc != 0 else None


def _check_bits(root: Path, files: Sequence[str]) -> str | None:
    bits_bin = _bin_path(root, "bits")
    if not bits_bin or not files or not (root / _BITS_TOML).is_file():
        return None
    cmd = [bits_bin, "style", "check", "--config", _BITS_TOML, *files]
    rc, out = _run_tool_cmd(root, cmd)
    if rc != 0 and "Violations: 0" not in out:
        return f"BITS:\n{out[-_MAX_SNIPPET_CHARS:]}"
    return None


def run_verify_gate(
    root: Path,
    *,
    files: Sequence[str],
    test_files: Sequence[str] = (),
    worker_tag: str = "main",
) -> GateReport:
    """Run ruff --fix, pytest, ruff, mypy, and bits without short-circuit."""
    clean_files = [f for f in files if (root / f).exists()]
    clean_tests = [t for t in test_files if (root / t).exists()]
    all_targets = [*clean_files, *clean_tests]
    raw_checks = (
        _check_ruff(root, all_targets),
        _check_pytest(root, clean_tests),
        _check_mypy(root, all_targets, worker_tag=worker_tag),
        _check_bits(root, clean_files),
    )
    failures = tuple(msg for msg in raw_checks if msg is not None)
    if not failures:
        return GateReport(
            passed=True, failures=(), summary="GATE_PASS: all checks green"
        )
    return GateReport(
        passed=False, failures=failures, summary="\n\n".join(failures)
    )


def _enforce_write_airlock(
    target: Path, allowed_paths: frozenset[Path] | None
) -> None:
    if allowed_paths is not None and target not in allowed_paths:
        raise PermissionError(f"Write denied outside shard airlock: {target}")


def _register_write_tools(
    reg: ToolRegistry, resolved_root: Path, scope: WishToolScope
) -> None:
    def _write(args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
        target = resolve_write_path(str(args["path"]), (resolved_root,))
        _enforce_write_airlock(target, scope.allowed_write_paths)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(args["content"]), encoding="utf-8")
        return Completed(f"Wrote {target}")

    def _edit(args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
        target = resolve_write_path(str(args["path"]), (resolved_root,))
        _enforce_write_airlock(target, scope.allowed_write_paths)
        return _apply_edit(target, str(args["old_text"]), str(args["new_text"]))

    def _batch(args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
        target = resolve_write_path(str(args["path"]), (resolved_root,))
        _enforce_write_airlock(target, scope.allowed_write_paths)
        return apply_batch_edit(target, args["edits"])

    def _gate(args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
        rep = run_verify_gate(
            resolved_root,
            files=[str(f) for f in args.get("files", ())],
            test_files=[str(t) for t in args.get("test_files", ())],
            worker_tag=scope.worker_tag,
        )
        return Completed(rep.summary, is_error=not rep.passed)

    reg.register(WRITE_SPEC, _write)
    reg.register(EDIT_SPEC, _edit)
    reg.register(BATCH_EDIT_SPEC, _batch)
    reg.register(VERIFY_GATE_SPEC, _gate)


def _read_slice(resolved_root: Path, args: Mapping[str, Any]) -> Completed:
    target = resolve_read_path(str(args["path"]), (resolved_root,))
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    lo = max(1, int(args.get("start_line") or 1))
    cap = min(len(lines), lo + 399)
    hi = min(len(lines), int(args.get("end_line") or cap))
    body = "\n".join(f"L{i}: {lines[i - 1]}" for i in range(lo, hi + 1))
    return Completed(body or "(empty)")


def build_wish_tool_registry(root: Path, scope: WishToolScope) -> ToolRegistry:
    """Build an isolated ephemeral ToolRegistry for one `/wish` worker."""
    reg = ToolRegistry()
    resolved_root = root.expanduser().resolve()

    def _read(args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
        return _read_slice(resolved_root, args)

    def _grep(args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
        raw_p = str(args.get("path") or "") or str(resolved_root)
        target = resolve_read_path(raw_p, (resolved_root,))
        return _run_grep_sync(target, str(args["pattern"]))

    reg.register(_WISH_READ_SPEC, _read)
    reg.register(GREP_SPEC, _grep)
    if scope.allow_write:
        _register_write_tools(reg, resolved_root, scope)
    if scope.allow_bash:
        def _bash(args: Mapping[str, Any], _ctx: ToolContext) -> Completed:
            rc, out = _run_tool_cmd(
                resolved_root, ["/bin/bash", "-lc", str(args["command"])]
            )
            return Completed(out[-4000:] or f"(exit {rc})", is_error=(rc != 0))

        reg.register(_WISH_BASH_SPEC, _bash)
    return reg
