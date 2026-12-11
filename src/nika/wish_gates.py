"""Async non-short-circuiting verify_gate, batch recon, and shard airlock."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal
from weakref import WeakKeyDictionary

import nextloop as nl

from nika import workspace as ws

from .proc import run_bounded_process
from .wish_prompts import CODE_EXTS, clean_workspace_files, write_text_atomic
from .wish_prompts import numbered_source as numbered_source

_BITS_TOML, _TESTS_DIR, _PY_EXT, _PATH_KEY = "bits.toml", "tests", ".py", "PATH"
_TOOL_BINS = ("node", "bits", "ruff", "mypy", "pytest")
_MYPY_LOCKS: WeakKeyDictionary[Any, Any] = WeakKeyDictionary()
TestFallback = Literal["all", "skip"]
_Args = Mapping[str, Any]
_ARR = {"type": "array", "items": {"type": "string"}}
_STR = {"type": "string", "minLength": 1}
_INT = {"type": ["integer", "null"], "minimum": 1}


def _spec(name: str, *, desc: str, props: dict[str, Any]) -> nl.ToolSpec:
    ro, m, e = name == "read", nl.ToolExecutionMode, nl.ToolEffect
    sch = {
        "type": "object", "properties": props,
        "required": [next(iter(props))], "additionalProperties": False,
    }
    return nl.ToolSpec(
        name, desc, sch, mode=m.PARALLEL if ro else m.EXCLUSIVE,
        effect=e.READ_ONLY if ro else e.NON_IDEMPOTENT,
    )


_GATE_SPEC = _spec(
    "verify_gate", desc="非短路只读并行门禁：ruff + pytest/mypy/bits",
    props={"files": _ARR, "test_files": _ARR},
)
_READ_SPEC = _spec(
    "read", desc="按行号读取工作区文件（最多 400 行）",
    props={"path": _STR, "start_line": _INT, "end_line": _INT},
)
_BASH_SPEC = _spec("bash", desc="运行验证或 PoC 脚本", props={"command": _STR})


@dataclass(frozen=True)
class GateReport:
    """Non-short-circuiting deterministic verification summary."""

    passed: bool
    failures: tuple[str, ...]
    summary: str
    cached: bool = False


GateCache = dict[str, GateReport]


@dataclass(frozen=True)
class WishToolScope:
    """Isolation capabilities granted to one ephemeral `/wish` worker."""

    allow_write: bool = False
    allow_bash: bool = False
    allowed_write_paths: frozenset[Path] | None = None
    worker_tag: str = "wish"
    base_env: Mapping[str, str] | None = None
    gate_cache: GateCache | None = None
    test_fallback: TestFallback = "all"
    cancel: asyncio.Event | None = None


def _abs(path: Path) -> Path: return path.expanduser().resolve()


def _bin(rr: Path, name: str) -> str | None:
    env_bin = os.environ.get("BITS_BIN", "").strip() if name == "bits" else ""
    home = Path.home()
    cands = [
        *([Path(env_bin).expanduser()] if env_bin else []),
        Path(sys.executable).parent / name,
        rr / ".venv/bin" / name,
        home / ".cargo/bin" / name,
        home / ".local/bin" / name,
    ]
    for c in cands:
        if c.is_file() and os.access(c, os.X_OK):
            return str(c)
    return shutil.which(name)


@functools.lru_cache(maxsize=16)
def _base_env(rr: Path) -> tuple[tuple[str, str], ...]:
    home = Path.home()
    host = (str(Path(h).parent) for h in map(shutil.which, _TOOL_BINS) if h)
    bits_env = os.environ.get("BITS_BIN", "").strip()
    bins = [
        *([str(Path(bits_env).expanduser().parent)] if bits_env else []),
        str(Path(sys.executable).parent),
        str(rr / ".venv/bin"),
        *host,
        str(home / ".cargo/bin"),
        str(home / ".local/bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    src = rr / "src"
    use_src = src.is_dir() and not (src / "__init__.py").is_file()
    pp = os.pathsep.join([str(src), str(rr)] if use_src else [str(rr)])
    return (
        ("HOME", str(Path.home())), ("TMPDIR", tempfile.gettempdir()),
        ("LANG", "en_US.UTF-8"), ("NO_COLOR", "1"), ("PYTHONPATH", pp),
        (_PATH_KEY, os.pathsep.join(dict.fromkeys(bins))),
        ("PYTHONDONTWRITEBYTECODE", "1"),
    )


def _tool_env(
    rr: Path, base: Mapping[str, str] | None = None
) -> dict[str, str]:
    env = dict(_base_env(rr))
    if not base:
        return env
    clean = ws._sanitize_env(base)
    if clean.get(_PATH_KEY):
        parts = [*env[_PATH_KEY].split(os.pathsep), clean[_PATH_KEY]]
        clean[_PATH_KEY] = os.pathsep.join(dict.fromkeys(parts))
    return {**env, **clean}


def _clip(out: str, cap: int = 1200) -> str:
    h = cap // 2
    return out if len(out) <= cap else f"{out[:h]}\n...\n{out[-h:]}"


async def _run_cmd(
    rr: Path, cmd: Sequence[str], sc: WishToolScope
) -> tuple[int, str]:
    if sc.cancel is not None and sc.cancel.is_set():
        raise asyncio.CancelledError
    res = await run_bounded_process(
        cmd, cwd=rr, env=_tool_env(rr, sc.base_env),
        max_seconds=120.0, cancel=sc.cancel,
    )
    if res.cancelled:
        raise asyncio.CancelledError
    if res.timed_out:
        return 124, "Timed out after 120s"
    rc = 1 if res.returncode is None else res.returncode
    return rc, (res.stdout + "\n" + res.stderr).strip()


def _positive_metric(out: str, name: str) -> bool:
    hits = re.findall(rf"{re.escape(name)}:\s*(\d+)", out)
    return any(int(v) > 0 for v in hits)


async def _check(
    rr: Path, label: str, cmd: Sequence[str], sc: WishToolScope
) -> str | None:
    rc, out = await _run_cmd(rr, cmd, sc)
    if label == "BITS":
        bad = (
            rc != 0
            or _positive_metric(out, "Scan errors")
            or _positive_metric(out, "Violations")
        )
    elif label == "PYTEST" and rc == 5:
        # pytest exit code 5 means no tests collected, not a code defect.
        bad = False
    else:
        bad = rc != 0
    if bad:
        return f"{label}:\n{_clip(out)}"
    return None


def _match_test(stem: str, tstem: str) -> bool:
    lo, ts = stem.lower(), tstem.lower()
    flat = lo.replace("_", "")
    return f"_{lo}_" in f"_{ts}_" or (len(flat) >= 5 and flat in ts)


def _resolve_tests(
    rr: Path, clean: Sequence[str], test_files: Sequence[str], fb: TestFallback
) -> list[str]:
    explicit = clean_workspace_files(rr, test_files)
    stems = [Path(f).stem for f in clean if f.endswith(_PY_EXT)]
    if not stems or not (rr / _TESTS_DIR).is_dir():
        return explicit
    matched = [
        str(p.relative_to(rr))
        for p in sorted((rr / _TESTS_DIR).rglob("test_*.py"))
        if not p.is_symlink() and "__pycache__" not in p.parts
        and any(_match_test(s, p.stem) for s in stems)
    ]
    return list(dict.fromkeys([*explicit, *matched])) or (
        [] if fb == "skip" else [_TESTS_DIR]
    )


def _prep_gate(
    rr: Path, files: Sequence[str], test_files: Sequence[str], fb: TestFallback
) -> tuple[list[str], list[str]]:
    clean = clean_workspace_files(rr, files)
    return clean, _resolve_tests(rr, clean, test_files, fb)


def _code_only(files: Sequence[str]) -> list[str]:
    return [f for f in files if Path(f).suffix.lower() in CODE_EXTS]


def _gate_digest(rr: Path, clean: Sequence[str], tests: Sequence[str]) -> str:
    h = hashlib.sha256()
    tagged = [*(f"C:{r}" for r in clean), *(f"T:{r}" for r in tests)]
    if (rr / _BITS_TOML).is_file():
        tagged.append(f"B:{_BITS_TOML}")
    for entry in sorted(set(tagged)):
        p = rr / entry[2:]
        h.update(entry.encode("utf-8") + b"\0")
        if p.is_file():
            h.update(p.read_bytes())
    return h.hexdigest()


def _bits_lines_for(lines: Sequence[str], fp: str) -> str:
    for raw in (fp, Path(fp).name):
        rx = re.compile(rf"(?:^|[/\\]){re.escape(raw)}:")
        hits = [ln for ln in lines if rx.search(ln)]
        if hits:
            return "\n".join(hits)[-1200:]
    return ""


async def bits_reports_batch(
    root: Path, files: Sequence[str], *, scope: WishToolScope | None = None
) -> dict[str, str]:
    """Run one async `bits style check` for all files and split per file."""
    rr, eff = _abs(root), scope or WishToolScope()
    bt, cfg = _bin(rr, "bits"), rr / _BITS_TOML
    clean = _code_only(clean_workspace_files(rr, files))
    if not bt or not clean or not cfg.is_file():
        return {}
    _, out = await _run_cmd(
        rr, [bt, "style", "check", "--config", str(cfg), *clean], eff
    )
    lines = out.splitlines()
    return {fp: _bits_lines_for(lines, fp) for fp in clean}


async def _mypy_check(
    rr: Path, py_targets: Sequence[str], sc: WishToolScope
) -> str | None:
    mypy_bin = _bin(rr, "mypy")
    if not mypy_bin or not py_targets:
        return None
    tag = hashlib.sha256(str(rr).encode()).hexdigest()[:12]
    cands = (rr / ".local/cache/mypy", rr / ".mypy_cache")
    fb = str(Path(tempfile.gettempdir()) / f"nika_wish_mypy_{tag}")
    cache = next((str(c) for c in cands if c.is_dir()), fb)
    locks = _MYPY_LOCKS.setdefault(asyncio.get_running_loop(), {})
    cmd = [mypy_bin, f"--cache-dir={cache}", *py_targets]
    async with locks.setdefault(rr, asyncio.Lock()):
        return await _check(rr, "MYPY", cmd, sc)


async def _run_checks(
    rr: Path, clean: Sequence[str], tests: Sequence[str], eff: WishToolScope
) -> tuple[str, ...]:
    py_t = list(dict.fromkeys(
        f for f in (*clean, *(t for t in tests if t != _TESTS_DIR))
        if f.endswith(_PY_EXT)
    ))
    rf, pt, bt = _bin(rr, "ruff"), _bin(rr, "pytest"), _bin(rr, "bits")
    r_err = await _check(
        rr, "RUFF", [rf, "check", "--output-format=concise", *py_t],
        eff,
    ) if rf and py_t else None
    fails = [r_err] if r_err else []
    coros: list[Awaitable[str | None]] = [_mypy_check(rr, py_t, eff)]
    if tests and pt:
        seed = f"{rr}:{os.getpid()}:{eff.worker_tag}:{id(eff.gate_cache)}"
        uid = hashlib.sha256(seed.encode()).hexdigest()[:10]
        pc = f"cache_dir={Path(tempfile.gettempdir()) / f'nika_wish_pt_{uid}'}"
        coros.append(_check(
            rr, "PYTEST",
            [pt, "-o", pc, "-q", "--tb=short", "--no-header", *tests], eff,
        ))
    code = _code_only(clean)
    if code and (rr / _BITS_TOML).is_file():
        if bt is None:
            fails.append(
                "BITS: bits.toml present but bits binary not found "
                "(set BITS_BIN or install bits)"
            )
        else:
            coros.append(_check(
                rr, "BITS",
                [bt, "style", "check", "--config", _BITS_TOML, *code], eff,
            ))
    fails.extend(m for m in await asyncio.gather(*coros) if m)
    return tuple(fails)


async def run_verify_gate_async(
    root: Path, *, files: Sequence[str],
    test_files: Sequence[str] = (), scope: WishToolScope | None = None,
    use_cache: bool = True,
) -> GateReport:
    """Async non-short-circuiting read-only gate over ruff/mypy/pytest/bits."""
    eff, rr = scope or WishToolScope(), _abs(root)
    clean, tests = await asyncio.to_thread(
        _prep_gate, rr, files, test_files, eff.test_fallback
    )
    if not clean and (files or not tests):
        err = "VERIFY_GATE: no existing workspace files matched"
        return GateReport(False, (err,), err)
    cache = (
        eff.gate_cache if use_cache and tests != [_TESTS_DIR] else None
    )
    if cache is not None:
        key = await asyncio.to_thread(_gate_digest, rr, clean, tests)
        if key in cache:
            return cache[key]
    fails = await _run_checks(rr, clean, tests, eff)
    if fails:
        return GateReport(False, fails, "\n\n".join(fails))
    rep = GateReport(True, (), "GATE_PASS: all checks green")
    if cache is not None:
        post = await asyncio.to_thread(_gate_digest, rr, clean, tests)
        cache[post] = replace(rep, cached=True)
    return rep


def run_verify_gate(
    root: Path, *, files: Sequence[str],
    test_files: Sequence[str] = (), worker_tag: str = "main",
) -> GateReport:
    """Synchronous convenience wrapper around `run_verify_gate_async`."""
    return asyncio.run(run_verify_gate_async(
        root, files=files, test_files=test_files,
        scope=WishToolScope(worker_tag=worker_tag),
    ))


@dataclass(frozen=True)
class _WishTools:
    rr: Path
    sc: WishToolScope

    def _wt(self, args: _Args) -> Path:
        t = ws.resolve_write_path(str(args["path"]), (self.rr,))
        allowed = self.sc.allowed_write_paths
        if allowed is not None and t not in allowed:
            raise PermissionError(f"Write denied outside shard airlock: {t}")
        return t

    async def read(self, a: _Args, _c: nl.ToolContext) -> nl.Completed:
        lo = max(1, int(a.get("start_line") or 1))
        cap = max(1, min(400, int(a.get("end_line") or (lo + 399)) - lo + 1))
        return nl.Completed(await asyncio.to_thread(
            numbered_source, self.rr, str(a["path"]), start=lo, max_lines=cap
        ))

    async def grep(self, a: _Args, _c: nl.ToolContext) -> nl.Completed:
        t = ws.resolve_read_path(str(a.get("path") or self.rr), (self.rr,))
        return await asyncio.to_thread(ws._run_grep_sync, t, str(a["pattern"]))

    def write(self, a: _Args, _c: nl.ToolContext) -> nl.Completed:
        t = self._wt(a)
        write_text_atomic(t, str(a["content"]))
        return nl.Completed(f"Wrote {t}")

    def edit(self, a: _Args, _c: nl.ToolContext) -> nl.Completed:
        o, n = str(a["old_text"]), str(a["new_text"])
        return ws._apply_edit(self._wt(a), o, n)

    def batch(self, a: _Args, _c: nl.ToolContext) -> nl.Completed:
        return ws.apply_batch_edit(self._wt(a), a["edits"])

    async def gate(self, a: _Args, c: nl.ToolContext) -> nl.Completed:
        files = [str(f) for f in a.get("files", ())]
        test_files = [str(t) for t in a.get("test_files", ())]
        if self.sc.allowed_write_paths is not None:
            for fp in (*files, *test_files):
                self._wt({"path": fp})
        rep = await run_verify_gate_async(
            self.rr, files=files, test_files=test_files,
            scope=replace(self.sc, cancel=c.cancel),
        )
        return nl.Completed(rep.summary, is_error=not rep.passed)

    async def bash(self, a: _Args, c: nl.ToolContext) -> nl.Completed:
        rc, out = await _run_cmd(
            self.rr, [ws._bash_executable(), "-c", str(a["command"])],
            replace(self.sc, cancel=c.cancel),
        )
        return nl.Completed(out[-4000:] or f"(exit {rc})", is_error=rc != 0)


def build_wish_tool_registry(
    root: Path, scope: WishToolScope
) -> nl.ToolRegistry:
    """Build an isolated async ToolRegistry for one ephemeral `/wish` worker."""
    reg, ts = nl.ToolRegistry(), _WishTools(_abs(root), scope)
    reg.register(_READ_SPEC, ts.read)
    reg.register(ws.GREP_SPEC, ts.grep)
    if scope.allow_write:
        for sp, fn in (
            (ws.WRITE_SPEC, ts.write), (ws.EDIT_SPEC, ts.edit),
            (ws.BATCH_EDIT_SPEC, ts.batch), (_GATE_SPEC, ts.gate),
        ):
            reg.register(sp, fn)
    if scope.allow_bash:
        reg.register(_BASH_SPEC, ts.bash)
    return reg
