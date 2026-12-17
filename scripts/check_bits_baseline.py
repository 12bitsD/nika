#!/usr/bin/env python3
"""Run Bits style check and gate on NEW violations vs bits-baseline.json.

Matches findings by (repo-relative file, rule_id, message, severity) without
line numbers, so inserting lines elsewhere in a file never produces false
positives; numeric metrics must not grow beyond the recorded baseline value.
Paths are handled with pathlib/os.path (never sed), so roots containing '&'
or spaces work unchanged. The baseline file is never rewritten.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any


def _rel_file(raw_file: str, root: Path) -> str:
    expanded = raw_file.replace("@ROOT@", str(root))
    resolved = expanded if os.path.isabs(expanded) else str(root / expanded)
    try:
        return Path(os.path.relpath(resolved, root)).as_posix()
    except ValueError:
        return expanded


def _not_worsened(current: Any, baseline: Any) -> bool:
    if isinstance(current, int | float) and isinstance(baseline, int | float):
        return current <= baseline
    return bool(current == baseline)


def _py_module_deps(path: Path, nika_root: Path) -> set[str]:
    deps: set[str] = set()
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return deps
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level:
            base = path.parent
            for _ in range(node.level - 1):
                base = base.parent
            mod = (node.module or "").replace(".", "/")
            cand = base / (mod + ".py") if mod else base / "__init__.py"
            if cand.is_file():
                deps.add(cand.relative_to(nika_root).as_posix())
    return deps


def _build_sccs(nika_root: Path) -> dict[str, tuple[str, ...]]:
    """Map each module in a multi-node import cycle to its sorted SCC tuple."""
    graph: dict[str, set[str]] = {}
    if nika_root.is_dir():
        for py in nika_root.rglob("*.py"):
            graph[py.relative_to(nika_root).as_posix()] = _py_module_deps(
                py, nika_root
            )
    idx_of: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    counter = [0]
    member_scc: dict[str, tuple[str, ...]] = {}

    def visit(v: str) -> None:
        idx_of[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in graph.get(v, ()):
            if w not in idx_of:
                visit(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], idx_of[w])
        if low[v] == idx_of[v]:
            comp: list[str] = []
            while True:
                w = stack.pop()
                on_stack.remove(w)
                comp.append(w)
                if w == v:
                    break
            if len(comp) > 1:
                key = tuple(sorted(comp))
                for m in comp:
                    member_scc[m] = key

    for v in list(graph):
        if v not in idx_of:
            visit(v)
    return member_scc


def _cycle_key(
    item: dict[str, Any], sccs: dict[str, tuple[str, ...]]
) -> tuple[str, ...]:
    actual = str(item.get("actual", ""))
    parts = [p.strip() for p in actual.split("->") if p.strip()]
    if not parts:
        return (str(item.get("file", "")),)
    return sccs.get(parts[0], tuple(sorted(set(parts))))


def filter_new_violations(
    baseline_results: list[dict[str, Any]],
    current_results: list[dict[str, Any]],
    root: Path,
) -> tuple[list[dict[str, Any]], int]:
    buckets: dict[tuple[str, str, str, str], list[Any]] = defaultdict(list)
    sccs = _build_sccs(root / "src" / "nika")
    known_cycles: set[tuple[str, ...]] = set()
    for item in baseline_results:
        if item.get("severity") != "violation":
            continue
        if (
            item.get("rule_id") == "BCS014"
            and item.get("message") == "dependency cycle detected"
        ):
            known_cycles.add(_cycle_key(item, sccs))
            continue
        key = (
            _rel_file(str(item.get("file", "")), root),
            str(item.get("rule_id", "")),
            str(item.get("message", "")),
            "violation",
        )
        buckets[key].append(item.get("actual"))

    new_violations: list[dict[str, Any]] = []
    suppressed = 0
    for item in current_results:
        if item.get("severity") != "violation":
            continue
        if (
            item.get("rule_id") == "BCS014"
            and item.get("message") == "dependency cycle detected"
        ):
            if _cycle_key(item, sccs) in known_cycles:
                suppressed += 1
            else:
                new_violations.append(item)
            continue
        key = (
            _rel_file(str(item.get("file", "")), root),
            str(item.get("rule_id", "")),
            str(item.get("message", "")),
            "violation",
        )
        candidates = buckets.get(key, [])
        match_idx = next(
            (
                idx
                for idx, base_actual in enumerate(candidates)
                if _not_worsened(item.get("actual"), base_actual)
            ),
            None,
        )
        if match_idx is None:
            new_violations.append(item)
        else:
            candidates.pop(match_idx)
            suppressed += 1
    return new_violations, suppressed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--bits-bin", required=True)
    parser.add_argument("--baseline", required=True, type=Path)
    parser.add_argument("paths", nargs="+")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    cmd = [
        args.bits_bin,
        "style",
        "check",
        "--config",
        str(root / "bits.toml"),
        "--format",
        "json",
        *args.paths,
    ]
    proc = subprocess.run(
        cmd, cwd=root, capture_output=True, text=True, check=False
    )
    try:
        scan = json.loads(proc.stdout)
    except json.JSONDecodeError:
        sys.stdout.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        if proc.returncode > 1:
            return proc.returncode
        sys.stderr.write("BITS_UNPARSED_OUTPUT: expected JSON scan results\n")
        return 1
    if not isinstance(scan, dict) or not isinstance(
        scan.get("results"), list
    ):
        sys.stderr.write("BITS_INVALID_SCHEMA: missing results[]\n")
        return proc.returncode if proc.returncode > 1 else 1
    scan_errors = scan.get("scan_errors") or []
    if scan_errors:
        sys.stderr.write(f"BITS_SCAN_ERRORS ({len(scan_errors)}):\n")
        for err in scan_errors:
            sys.stderr.write(f"  {err}\n")
        return proc.returncode if proc.returncode > 1 else 1
    summary = scan.get("summary")
    files_scanned = (
        summary.get("files_scanned") if isinstance(summary, dict) else None
    )
    if not isinstance(files_scanned, int) or files_scanned <= 0:
        sys.stderr.write(
            "BITS_ZERO_FILES_SCANNED: summary.files_scanned must be > 0\n"
        )
        return proc.returncode if proc.returncode > 1 else 1
    results = scan["results"]

    baseline_path = (
        args.baseline if args.baseline.is_absolute() else (root / args.baseline)
    )
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    new_violations, suppressed = filter_new_violations(
        baseline.get("results", []), results, root
    )
    warnings = sum(1 for r in results if r.get("severity") == "warning")
    print(
        f"BITS_BASELINE: suppressed_known={suppressed} "
        f"new_violations={len(new_violations)} warnings={warnings}"
    )
    if new_violations:
        sys.stderr.write("New Bits style violations (not in baseline):\n")
        for item in new_violations:
            line = item.get("range", {}).get("start", {}).get("line", 0)
            rel = _rel_file(str(item.get("file", "")), root)
            sys.stderr.write(
                f"  {rel}:{line} [{item.get('rule_id')}] "
                f"{item.get('message')} (actual={item.get('actual')})\n"
            )
        return 1
    if proc.returncode not in (0, 1):
        sys.stderr.write(proc.stderr)
        return proc.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
