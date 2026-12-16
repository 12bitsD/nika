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


def filter_new_violations(
    baseline_results: list[dict[str, Any]],
    current_results: list[dict[str, Any]],
    root: Path,
) -> tuple[list[dict[str, Any]], int]:
    buckets: dict[tuple[str, str, str, str], list[Any]] = defaultdict(list)
    for item in baseline_results:
        if item.get("severity") != "violation":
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
