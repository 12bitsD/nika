#!/usr/bin/env python3
"""Run full-tree mypy, preserve raw output, and fail only on NEW diagnostics.

Every raw mypy line is printed unchanged. Diagnostics are compared against
scripts/mypy-baseline.json by (repo-relative file, error code, message)
without line numbers, so moving code does not mask or invent errors while
any genuinely new type error fails the gate.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

_DIAG_RE = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+):(?:\d+:)? error: (?P<msg>.*?)"
    r"(?:\s+\[(?P<code>[a-z0-9-]+)\])?$"
)


def _rel_file(raw_file: str, root: Path) -> str:
    try:
        return Path(os.path.relpath(raw_file, root)).as_posix()
    except ValueError:
        return raw_file


def parse_diagnostics(
    output: str, root: Path
) -> tuple[Counter[tuple[str, str, str]], int]:
    counts: Counter[tuple[str, str, str]] = Counter()
    total = 0
    for raw_line in output.splitlines():
        match = _DIAG_RE.match(raw_line.strip())
        if match is None:
            continue
        total += 1
        key = (
            _rel_file(match.group("file"), root),
            match.group("code") or "",
            match.group("msg").strip(),
        )
        counts[key] += 1
    return counts, total


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--mypy-bin", required=True)
    parser.add_argument("--baseline", required=True, type=Path)
    parser.add_argument("paths", nargs="+")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    env = dict(os.environ)
    env["MYPYPATH"] = str(root / "tests") + (
        os.pathsep + env["MYPYPATH"] if env.get("MYPYPATH") else ""
    )
    proc = subprocess.run(
        [args.mypy_bin, *args.paths],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.stdout:
        sys.stdout.write(proc.stdout)
        if not proc.stdout.endswith("\n"):
            sys.stdout.write("\n")
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    sys.stdout.flush()

    current, total = parse_diagnostics(proc.stdout, root)
    baseline_path = args.baseline
    known: Counter[tuple[str, str, str]] = Counter()
    if baseline_path.is_file():
        data = json.loads(baseline_path.read_text(encoding="utf-8"))
        for entry in data.get("entries", []):
            known[
                (
                    str(entry.get("file", "")),
                    str(entry.get("code", "")),
                    str(entry.get("message", "")),
                )
            ] += 1

    new_errors = current - known
    new_count = sum(new_errors.values())
    legacy_count = total - new_count
    if new_count:
        sys.stderr.write(f"NEW_MYPY_ERRORS ({new_count}):\n")
        for (file, code, msg), count in sorted(new_errors.items()):
            suffix = f" [{code}]" if code else ""
            sys.stderr.write(f"  {file}: {msg}{suffix} (x{count})\n")
        return 1
    if total == 0:
        print("MYPY_STATUS: clean (0 errors across src tests scripts)")
        return 0 if proc.returncode in (0, 1) else proc.returncode
    print(
        f"MYPY_STATUS: known legacy errors: {legacy_count}; "
        f"new mypy errors: 0 (strict full-tree mypy is NOT clean yet)"
    )
    return 0 if proc.returncode in (0, 1) else proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
