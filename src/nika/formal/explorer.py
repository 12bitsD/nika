"""Deterministic bounded state explorer with mandatory mutation self-check.

`run_state_check(spec)` drives either a production Python `step(state, event)`
(`lang="python"`) or a production ES module in Node (`lang="node"`, never a
Python re-implementation). It deduplicates states by `key_of(state)` via BFS,
reconstructs shortest counterexample event traces, fails closed on truncation,
and rejects vacuous proofs unless every declared mutant triggers an invariant
violation.
"""

from __future__ import annotations

import ast
import copy
import importlib
import importlib.util
import inspect
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import types
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, is_dataclass, replace
from pathlib import Path
from typing import Any, cast

from nika.formal.receipt import (
    FormalReceipt,
    receipt_path_for,
    validate_task_id,
    write_receipt,
)
from nika.workspace.workspace import resolve_read_path

DEFAULT_MAX_STATES = 50_000
MAX_ALLOWED_STATES = 200_000
_BRIDGE_PATH = Path(__file__).with_name("node_bridge.mjs")
_KNOWN_SPEC_KEYS = frozenset(
    {
        "task_id",
        "lang",
        "module",
        "step_fn",
        "step",
        "state_of",
        "initial_fn",
        "initial_factory",
        "initials",
        "events",
        "events_expr",
        "key_of",
        "key_expr",
        "invariants",
        "mutants",
        "max_states",
        "allow_no_mutants",
        "scan_bypass",
        "managed_fields",
        "unmodeled_entrypoints",
        "out_dir",
    }
)


@dataclass(frozen=True)
class Counterexample:
    invariant: str
    events: tuple[Any, ...]
    state: Any
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "invariant": self.invariant,
            "events": [_json_safe(e) for e in self.events],
            "state": _json_safe(self.state),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ExplorationResult:
    target: str
    reachable_states: int
    transitions: int
    truncated: bool
    invariants: dict[str, str]
    shortest_counterexample: Counterexample | None
    invariant_errors: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class MutantOutcome:
    name: str
    killed: bool
    counterexample: Counterexample | None = None


@dataclass(frozen=True)
class StateCheckResult:
    ok: bool
    target: str
    reachable_states: int
    transitions: int
    truncated: bool
    invariants: dict[str, str]
    mutants_killed: tuple[str, ...]
    mutants_survived: tuple[str, ...]
    vacuous_proof: bool
    shortest_counterexample: Counterexample | None
    mutant_outcomes: tuple[MutantOutcome, ...]
    unmodeled_entrypoints: tuple[str, ...]
    bypass_writes: tuple[str, ...]
    elapsed_ms: int
    receipt_path: str = ""

    def to_receipt(self, task_id: str) -> FormalReceipt:
        return FormalReceipt(
            task_id=task_id,
            target=self.target,
            ok=self.ok,
            reachable_states=self.reachable_states,
            transitions=self.transitions,
            truncated=self.truncated,
            invariants=dict(self.invariants),
            mutants_killed=self.mutants_killed,
            mutants_survived=self.mutants_survived,
            vacuous_proof=self.vacuous_proof,
            shortest_counterexample=(
                self.shortest_counterexample.to_dict()
                if self.shortest_counterexample is not None
                else None
            ),
            unmodeled_entrypoints=self.unmodeled_entrypoints,
            bypass_writes=self.bypass_writes,
            elapsed_ms=self.elapsed_ms,
            mutant_counterexamples={
                m.name: m.counterexample.to_dict()
                for m in self.mutant_outcomes
                if m.counterexample is not None
            },
        )


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if is_dataclass(value) and not isinstance(value, type):
        return {
            k: _json_safe(getattr(value, k))
            for k in value.__dataclass_fields__
        }
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, bytes):
        return [_json_safe(v) for v in value]
    return repr(value)


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return tuple(sorted((str(k), _freeze(v)) for k, v in value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(v) for v in value)
    if isinstance(value, (set, frozenset)):
        return tuple(sorted((_freeze(v) for v in value), key=repr))
    return value


def _default_key_of(state: Any) -> Any:
    return json.dumps(_json_safe(state), sort_keys=True, ensure_ascii=False)


def _pred_arity(fn: Callable[..., Any]) -> int:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return 1
    count = 0
    for param in sig.parameters.values():
        if param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            count += 1
        elif param.kind == inspect.Parameter.VAR_POSITIONAL:
            return 3
    return max(1, min(count, 3))


def _event_label(ev: Any) -> Any:
    if isinstance(ev, Mapping):
        return ev.get("label") or ev.get("type") or dict(ev)
    return ev


def _replay(
    parents: Mapping[Any, tuple[Any, Any] | None], key: Any, last_ev: Any = ...
) -> tuple[Any, ...]:
    trace: list[Any] = []
    if last_ev is not ...:
        trace.append(_event_label(last_ev))
    cur = key
    while True:
        link = parents.get(cur)
        if link is None:
            break
        prev, ev = link
        trace.append(_event_label(ev))
        cur = prev
    trace.reverse()
    return tuple(trace)


def _eval_invariants(
    predicates: Sequence[tuple[str, Callable[..., Any], int]],
    state: Any,
    event: Any = ...,
    next_state: Any = ...,
    *,
    arity_filter: int | None = None,
) -> tuple[str, str] | None:
    transition_check = event is not ...
    for name, fn, arity in predicates:
        if arity_filter is not None:
            if arity_filter == 1 and arity != 1:
                continue
            if arity_filter == 3 and arity == 1:
                continue
        elif (transition_check and arity == 1) or (
            not transition_check and arity >= 2
        ):
            continue
        try:
            if arity == 1:
                ok = bool(fn(state))
            elif arity == 2:
                ok = bool(fn(state, next_state))
            else:
                ok = bool(fn(state, event, next_state))
        except Exception as exc:
            return name, f"__ERROR__:{type(exc).__name__}: {exc}"
        if not ok:
            return name, "predicate returned false"
    return None


def explore_python(
    *,
    step: Callable[[Any, Any], Any],
    initials: Iterable[Any],
    events: Sequence[Any] | Callable[[Any], Sequence[Any]],
    key_of: Callable[[Any], Any],
    invariants: Mapping[str, Callable[..., bool]],
    max_states: int = DEFAULT_MAX_STATES,
    state_of: Callable[[Any], Any] | None = None,
    target: str = "",
    timeout: float = 60.0,
) -> ExplorationResult:
    """Exhaustive bounded BFS over `key_of(state)` with shortest counterexamples."""
    deadline = time.monotonic() + timeout
    extract = state_of if state_of is not None else (lambda x: x)
    predicates = [
        (name, fn, _pred_arity(fn)) for name, fn in invariants.items()
    ]
    inv_status = {name: "PASS" for name in invariants}
    inv_errors: dict[str, str] = {}
    cexs: dict[str, Counterexample] = {}
    parents: dict[Any, tuple[Any, Any] | None] = {}
    states: dict[Any, Any] = {}
    queue: deque[Any] = deque()
    transitions = 0
    truncated = False

    def record(key: Any, ev: Any, st: Any, bad: tuple[str, str]) -> None:
        name, detail = bad
        if detail.startswith("__ERROR__:"):
            inv_status[name] = "ERROR"
            inv_errors.setdefault(name, detail[len("__ERROR__:") :])
            return
        inv_status[name] = "FAIL"
        if name not in cexs:
            last = ... if ev is ... else ev
            cexs[name] = Counterexample(
                invariant=name,
                events=_replay(parents, key, last),
                state=_json_safe(st),
                detail=detail,
            )

    for init in initials:
        if time.monotonic() > deadline:
            truncated = True
            break
        snap_init = copy.deepcopy(init)
        k = _freeze(key_of(snap_init))
        bad = _eval_invariants(predicates, snap_init, arity_filter=1)
        if bad is not None:
            parents.setdefault(k, None)
            record(k, ..., snap_init, bad)
        if k in states:
            continue
        if len(states) >= max_states:
            truncated = True
            break
        parents[k] = None
        states[k] = snap_init
        queue.append(k)

    while queue and not truncated:
        if time.monotonic() > deadline:
            truncated = True
            break
        key = queue.popleft()
        state = states[key]
        evs = events(copy.deepcopy(state)) if callable(events) else events
        for ev in evs:
            if time.monotonic() > deadline:
                truncated = True
                break
            before = copy.deepcopy(state)
            next_state = extract(step(copy.deepcopy(before), copy.deepcopy(ev)))
            transitions += 1
            bad_tr = _eval_invariants(
                predicates, before, ev, next_state, arity_filter=3
            )
            if bad_tr is not None:
                record(key, ev, next_state, bad_tr)
            bad_st = _eval_invariants(
                predicates, next_state, arity_filter=1
            )
            if bad_st is not None:
                record(key, ev, next_state, bad_st)
            nk = _freeze(key_of(next_state))
            if nk in states:
                continue
            if len(states) >= max_states:
                truncated = True
                break
            parents[nk] = (key, ev)
            states[nk] = copy.deepcopy(next_state)
            queue.append(nk)

    shortest = (
        min(cexs.values(), key=lambda c: len(c.events)) if cexs else None
    )
    return ExplorationResult(
        target=target,
        reachable_states=len(states),
        transitions=transitions,
        truncated=truncated,
        invariants=inv_status,
        shortest_counterexample=shortest,
        invariant_errors=inv_errors,
    )


def _resolve_path(raw: str, cwd: Path, read_roots: Sequence[Path]) -> Path:
    allowed = tuple(r.resolve() for r in read_roots) if read_roots else (cwd,)
    roots = (
        (cwd, *allowed)
        if any(cwd == r or r in cwd.parents for r in allowed)
        else allowed
    )
    return resolve_read_path(raw, roots)


def _load_py_module(path: Path, tag: str) -> types.ModuleType:
    mod_name = f"_nika_formal_{tag}_{abs(hash(str(path)))}"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load python module: {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


_DENIED_CALLBACK_ROOTS = frozenset(
    {
        "builtins",
        "os",
        "sys",
        "subprocess",
        "importlib",
        "shutil",
        "socket",
        "ctypes",
        "pty",
        "posix",
        "nt",
        "pathlib",
        "asyncio",
    }
)


def _resolve_module_attr(mod: types.ModuleType, attr: str) -> Callable[..., Any]:
    """Resolve `fn` or `Class.method` (binding a zero-arg instance for methods)."""
    obj: Any = mod
    parts = attr.split(".")
    for part in parts:
        obj = getattr(obj, part)
    if isinstance(obj, type):
        raise TypeError(f"{attr!r} is a class, expected function or method")
    if len(parts) >= 2:
        parent: Any = mod
        for part in parts[:-1]:
            parent = getattr(parent, part)
        if isinstance(parent, type):
            obj = getattr(parent(), parts[-1])
    if not callable(obj):
        raise TypeError(f"{attr!r} is not callable")
    return cast(Callable[..., Any], obj)


def _resolve_callable(
    ref: Any, cwd: Path, read_roots: Sequence[Path]
) -> Callable[..., Any]:
    if callable(ref):
        return cast(Callable[..., Any], ref)
    if not isinstance(ref, str) or ":" not in ref:
        raise ValueError(f"expected callable or 'module.py:attr', got {ref!r}")
    mod_part, attr = ref.rsplit(":", 1)
    root_name = mod_part.split(".", 1)[0].split("/", 1)[0]
    if root_name in _DENIED_CALLBACK_ROOTS:
        raise PermissionError(f"denied callback module: {mod_part!r}")
    if mod_part.endswith(".py") or "/" in mod_part:
        mod = _load_py_module(_resolve_path(mod_part, cwd, read_roots), "ref")
    else:
        if mod_part in sys.stdlib_module_names:
            raise PermissionError(
                f"stdlib callback module denied (use a workspace .py file): {mod_part!r}"
            )
        found = importlib.util.find_spec(mod_part)
        if found is None or not found.origin:
            raise ImportError(f"callback module not found: {mod_part!r}")
        origin = Path(found.origin).resolve()
        allowed = tuple(r.resolve() for r in read_roots) if read_roots else (cwd,)
        if not any(origin == r or r in origin.parents for r in allowed):
            raise PermissionError(
                f"callback module outside allowed read roots: {mod_part!r}"
            )
        mod = importlib.import_module(mod_part)
    return _resolve_module_attr(mod, attr)


def _iter_named_functions(
    body: Sequence[ast.stmt], target_name: str, prefix: str = ""
) -> Iterable[ast.FunctionDef | ast.AsyncFunctionDef]:
    for node in body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            qual = f"{prefix}{node.name}"
            if node.name == target_name or qual == target_name:
                yield node
        elif isinstance(node, ast.ClassDef):
            yield from _iter_named_functions(
                node.body, target_name, prefix=f"{prefix}{node.name}."
            )


def _guard_mutated_step(
    module_path: Path, step_fn: str, guard_substr: str, value: bool
) -> Callable[[Any, Any], Any]:
    """Compile an in-memory copy of `step_fn` (function or Class.method) with one `if` guard forced."""
    source = module_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(module_path))
    flipped = 0
    for node in _iter_named_functions(tree.body, step_fn):
        for sub in ast.walk(node):
            if isinstance(sub, ast.If) and guard_substr in ast.unparse(sub.test):
                sub.test = ast.Constant(value=value)
                flipped += 1
    if flipped == 0:
        raise ValueError(
            f"mutant guard {guard_substr!r} not found in {module_path}:{step_fn}"
        )
    ast.fix_missing_locations(tree)
    mod_name = f"_nika_formal_mutant_{abs(hash((str(module_path), step_fn, guard_substr)))}"
    mutant_mod = types.ModuleType(mod_name)
    mutant_mod.__file__ = str(module_path)
    sys.modules[mod_name] = mutant_mod
    exec(compile(tree, str(module_path), "exec"), mutant_mod.__dict__)  # noqa: S102
    fn = _resolve_module_attr(mutant_mod, step_fn)
    return cast(Callable[[Any, Any], Any], fn)


def _matches_when(state: Any, event: Any, when: Mapping[str, Any]) -> bool:
    for key, expected in when.items():
        if key == "event":
            actual = (
                event.get("type") if isinstance(event, Mapping) else event
            )
            if actual != expected and _event_label(event) != expected:
                return False
        elif isinstance(state, Mapping):
            if state.get(key) != expected:
                return False
        elif getattr(state, key, ...) != expected:
            return False
    return True


def _set_fields(state: Any, fields: Mapping[str, Any]) -> Any:
    if is_dataclass(state) and not isinstance(state, type):
        return replace(state, **dict(fields))
    if isinstance(state, Mapping):
        return {**state, **fields}
    clone = copy.copy(state)
    for key, val in fields.items():
        setattr(clone, key, val)
    return clone


def _build_python_mutant_step(
    orig_step: Callable[[Any, Any], Any],
    mutant: Mapping[str, Any],
    *,
    extract: Callable[[Any], Any],
    module_path: Path | None,
    step_fn: str,
    cwd: Path,
    read_roots: Sequence[Path],
) -> tuple[Callable[[Any, Any], Any], Callable[[Any], Any] | None]:
    """Return `(mutant_step, state_of)`; wrapper mutants emit states directly."""
    base = orig_step
    if "step" in mutant:
        base = _resolve_callable(mutant["step"], cwd, read_roots)
    elif "disable_guard" in mutant:
        if module_path is None:
            raise ValueError("disable_guard requires a file-backed module")
        force_val = bool(
            mutant.get("force_guard_value", mutant.get("value", False))
        )
        base = _guard_mutated_step(
            module_path,
            step_fn,
            str(mutant["disable_guard"]),
            force_val,
        )
    when = mutant.get("when")
    fields = mutant.get("set_fields")
    mode = mutant.get("mode")
    if not when and not fields and mode != "identity":
        return base, extract

    def wrapped(state: Any, event: Any) -> Any:
        if when and not _matches_when(state, event, when):
            return extract(base(state, event))
        if mode == "identity":
            return state
        nxt = extract(base(state, event))
        return _set_fields(nxt, fields) if fields else nxt

    return wrapped, None


def _run_node_job(payload: Mapping[str, Any], timeout: float) -> dict[str, Any]:
    node = shutil.which("node")
    if node is None:
        raise RuntimeError("node executable not found on PATH")
    proc = subprocess.Popen(
        [node, str(_BRIDGE_PATH)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(json.dumps(payload), timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        raise TimeoutError(f"node state exploration exceeded {timeout}s") from None
    if proc.returncode != 0:
        raise RuntimeError(f"node bridge failed: {err.strip()}")
    return dict(json.loads(out))


def _explore_node(
    payload: Mapping[str, Any], timeout: float
) -> ExplorationResult:
    raw = _run_node_job(payload, timeout)
    cex_raw = raw.get("shortest_counterexample")
    cex = (
        Counterexample(
            invariant=str(cex_raw["invariant"]),
            events=tuple(cex_raw.get("events") or ()),
            state=cex_raw.get("state"),
            detail=str(cex_raw.get("detail") or ""),
        )
        if isinstance(cex_raw, Mapping) and cex_raw.get("invariant")
        else None
    )
    return ExplorationResult(
        target=str(raw.get("target") or payload.get("target") or ""),
        reachable_states=int(raw.get("reachable_states") or 0),
        transitions=int(raw.get("transitions") or 0),
        truncated=bool(raw.get("truncated", True)),
        invariants={str(k): str(v) for k, v in (raw.get("invariants") or {}).items()},
        shortest_counterexample=cex,
        invariant_errors={
            str(k): str(v)
            for k, v in (raw.get("invariant_errors") or {}).items()
        },
    )


_SKIP_SCAN_DIRS = frozenset(
    {".git", ".venv", ".local", "__pycache__", "node_modules", "vendor", ".nika"}
)


def _target_field(target: ast.AST, fields: frozenset[str]) -> str | None:
    if isinstance(target, ast.Attribute) and target.attr in fields:
        return target.attr
    if (
        isinstance(target, ast.Subscript)
        and isinstance(target.slice, ast.Constant)
        and isinstance(target.slice.value, str)
        and target.slice.value in fields
    ):
        return target.slice.value
    return None


def _scan_bypass_writes(
    module_path: Path, step_fn: str, managed_fields: Sequence[str]
) -> tuple[str, ...]:
    fields = frozenset(managed_fields)
    if not fields:
        return ()
    findings: list[str] = []
    root = module_path.parent
    files_checked = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_SCAN_DIRS)
        for fname in sorted(filenames):
            if not fname.endswith(".py"):
                continue
            files_checked += 1
            if files_checked > 400:
                return tuple(findings)
            py = Path(dirpath) / fname
            if py.name.startswith("test_"):
                continue
            try:
                tree = ast.parse(py.read_text(encoding="utf-8"), str(py))
            except (OSError, SyntaxError):
                continue
            same_module = py.resolve() == module_path.resolve()
            lines = py.read_text(encoding="utf-8").splitlines()
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef):
                    if same_module and node.name == step_fn.rsplit(".", 1)[-1]:
                        continue
                    for sub in ast.walk(node):
                        if not isinstance(
                            sub, ast.Assign | ast.AnnAssign | ast.AugAssign
                        ):
                            continue
                        targets = (
                            list(sub.targets)
                            if isinstance(sub, ast.Assign)
                            else [sub.target]
                        )
                        for tgt in targets:
                            fld = _target_field(tgt, fields)
                            if fld is not None:
                                snippet = (
                                    lines[sub.lineno - 1].strip()
                                    if 0 < sub.lineno <= len(lines)
                                    else fld
                                )
                                findings.append(
                                    f"{py}:{sub.lineno}: {node.name}: {snippet}"
                                )
    return tuple(findings)


def _bound_max_states(raw: Any) -> int:
    limit = int(raw if raw is not None else DEFAULT_MAX_STATES)
    if limit < 1:
        raise ValueError("max_states must be >= 1")
    return min(limit, MAX_ALLOWED_STATES)


def _relpath_display(path: Path, cwd: Path) -> str:
    try:
        return str(path.relative_to(cwd))
    except ValueError:
        return str(path)


def run_state_check(
    spec: Mapping[str, Any],
    *,
    cwd: Path | None = None,
    read_roots: Sequence[Path] | None = None,
    out_dir: Path | None = None,
    timeout: float = 60.0,
) -> StateCheckResult:
    """Run bounded state exploration + mandatory mutation self-check."""
    unknown = set(spec) - _KNOWN_SPEC_KEYS
    if unknown:
        raise ValueError(f"unknown state_check spec keys: {sorted(unknown)}")
    started = time.monotonic()
    base_dir = (cwd if cwd is not None else Path.cwd()).resolve()
    roots = tuple(read_roots) if read_roots else (base_dir,)
    lang = str(spec.get("lang") or "python").strip().lower()
    if lang not in {"python", "node"}:
        raise ValueError(f"unsupported state_check lang: {lang!r}")
    step_fn = str(spec.get("step_fn") or "step")
    module_path: Path | None = None
    if "module" in spec and spec["module"]:
        module_path = _resolve_path(str(spec["module"]), base_dir, roots)
        target = f"{_relpath_display(module_path, base_dir)}:{step_fn}"
    else:
        target = f"<python>:{step_fn}"
    max_states = _bound_max_states(spec.get("max_states"))
    mutants = [dict(m) for m in spec.get("mutants") or ()]
    invariants = dict(spec.get("invariants") or {})
    if not invariants:
        raise ValueError("state_check requires at least one invariant")

    if lang == "python":
        mod: types.ModuleType | None = None
        if module_path is not None:
            mod = _load_py_module(module_path, "target")
            orig_step = _resolve_module_attr(mod, step_fn)
        elif callable(spec.get("step")):
            orig_step = spec["step"]
        elif "step" in spec:
            orig_step = _resolve_callable(spec["step"], base_dir, roots)
        else:
            raise ValueError("python state_check requires 'module' or 'step'")
        extract_opt = (
            _resolve_callable(spec["state_of"], base_dir, roots)
            if "state_of" in spec
            else None
        )
        extract = extract_opt if extract_opt is not None else (lambda x: x)
        if "initial_factory" in spec:
            factory = _resolve_callable(
                spec["initial_factory"], base_dir, roots
            )
            initials = list(factory(spec.get("initials") or []))
        elif "initial_fn" in spec and spec["initial_fn"]:
            init_ref = str(spec["initial_fn"])
            init_fn = (
                _resolve_callable(init_ref, base_dir, roots)
                if ":" in init_ref
                else _resolve_module_attr(mod, init_ref)
                if mod is not None
                else None
            )
            if init_fn is None:
                raise ValueError(
                    "python initial_fn requires 'module' or 'module.py:fn'"
                )
            initials = [init_fn()]
        else:
            initials = list(spec.get("initials") or [])
        raw_events = spec.get("events") or ()
        events: Any = (
            _resolve_callable(raw_events, base_dir, roots)
            if isinstance(raw_events, str)
            else list(raw_events)
        )
        key_of = (
            _resolve_callable(spec["key_of"], base_dir, roots)
            if "key_of" in spec
            else _default_key_of
        )
        py_invs = {
            name: _resolve_callable(fn, base_dir, roots)
            for name, fn in invariants.items()
        }
        base_res = explore_python(
            step=orig_step,
            initials=initials,
            events=events,
            key_of=key_of,
            invariants=py_invs,
            max_states=max_states,
            state_of=extract,
            target=target,
            timeout=timeout,
        )
        outcomes: list[MutantOutcome] = []
        for idx, mutant in enumerate(mutants):
            mname = str(mutant.get("name") or f"mutant_{idx}")
            mut_step, mut_extract = _build_python_mutant_step(
                orig_step,
                mutant,
                extract=extract,
                module_path=module_path,
                step_fn=step_fn,
                cwd=base_dir,
                read_roots=roots,
            )
            mres = explore_python(
                step=mut_step,
                initials=initials,
                events=events,
                key_of=key_of,
                invariants=py_invs,
                max_states=max_states,
                state_of=mut_extract,
                target=f"{target}#{mname}",
                timeout=timeout,
            )
            killed = any(v == "FAIL" for v in mres.invariants.values())
            outcomes.append(
                MutantOutcome(
                    name=mname,
                    killed=killed,
                    counterexample=mres.shortest_counterexample if killed else None,
                )
            )
    else:
        if module_path is None:
            raise ValueError("node state_check requires 'module'")
        payload: dict[str, Any] = {
            "module": str(module_path),
            "target": target,
            "step_fn": step_fn,
            "initial_fn": spec.get("initial_fn"),
            "initials": spec.get("initials") or [],
            "events": spec.get("events") or [],
            "events_expr": spec.get("events_expr"),
            "key_expr": spec.get("key_expr"),
            "invariants": invariants,
            "max_states": max_states,
            "mutant": None,
        }
        base_res = _explore_node(payload, timeout)
        outcomes = []
        for idx, mutant in enumerate(mutants):
            mname = str(mutant.get("name") or f"mutant_{idx}")
            mres = _explore_node(
                {**payload, "target": f"{target}#{mname}", "mutant": mutant},
                timeout,
            )
            killed = any(v == "FAIL" for v in mres.invariants.values())
            outcomes.append(
                MutantOutcome(
                    name=mname,
                    killed=killed,
                    counterexample=mres.shortest_counterexample if killed else None,
                )
            )

    killed_names = tuple(m.name for m in outcomes if m.killed)
    survived_names = tuple(m.name for m in outcomes if not m.killed)
    allow_no_mutants = bool(spec.get("allow_no_mutants", False))
    vacuous = (
        bool(survived_names)
        or (not mutants and not allow_no_mutants)
        or base_res.reachable_states == 0
    )
    base_clean = (
        not base_res.truncated
        and base_res.reachable_states > 0
        and not base_res.invariant_errors
        and all(v == "PASS" for v in base_res.invariants.values())
    )
    ok = base_clean and not vacuous

    bypass: tuple[str, ...] = ()
    if spec.get("scan_bypass") and module_path is not None and lang == "python":
        bypass = _scan_bypass_writes(
            module_path, step_fn, [str(f) for f in spec.get("managed_fields") or ()]
        )
    unmodeled = tuple(
        str(x) for x in spec.get("unmodeled_entrypoints") or ()
    )
    elapsed_ms = int((time.monotonic() - started) * 1000)

    receipt_path = ""
    task_id = str(spec.get("task_id") or "").strip()
    if task_id:
        validate_task_id(task_id)
        resolved_out = out_dir
        if resolved_out is None and spec.get("out_dir") is not None:
            resolved_out = _resolve_path(
                str(spec["out_dir"]), base_dir, roots
            )
        receipt_path = str(receipt_path_for(task_id, resolved_out))

    result = StateCheckResult(
        ok=ok,
        target=base_res.target,
        reachable_states=base_res.reachable_states,
        transitions=base_res.transitions,
        truncated=base_res.truncated,
        invariants=base_res.invariants,
        mutants_killed=killed_names,
        mutants_survived=survived_names,
        vacuous_proof=vacuous,
        shortest_counterexample=base_res.shortest_counterexample,
        mutant_outcomes=tuple(outcomes),
        unmodeled_entrypoints=unmodeled,
        bypass_writes=bypass,
        elapsed_ms=elapsed_ms,
        receipt_path=receipt_path,
    )
    if task_id:
        write_receipt(result.to_receipt(task_id), Path(receipt_path))
    return result
