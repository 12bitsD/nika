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
_LINELESS_ERR_RE = re.compile(
    r"^(?:(?P<file>[^:\n]+):)?\s*error:\s*(?P<msg>.*?)"
    r"(?:\s+\[(?P<code>[a-z0-9-]+)\])?$"
)
_SUMMARY_RE = re.compile(r"^Found (\d+) error")
_COMPLETION_RE = re.compile(
    r"(?m)^(?:Found \d+ errors? in \d+ files?|"
    r"Success: no issues found in \d+ source files?)"
)


def _rel_file(raw_file: str, root: Path) -> str:
    resolved = raw_file if os.path.isabs(raw_file) else str(root / raw_file)
    try:
        return Path(os.path.relpath(resolved, root)).as_posix()
    except ValueError:
        return raw_file


def _parse_one_line(
    line: str, root: Path, counts: Counter[tuple[str, str, str]]
) -> None:
    match = _DIAG_RE.match(line)
    if match is not None:
        counts[
            (
                _rel_file(match.group("file"), root),
                match.group("code") or "",
                match.group("msg").strip(),
            )
        ] += 1
        return
    bare = _LINELESS_ERR_RE.match(line)
    if bare is not None:
        raw_file = bare.group("file") or "<global>"
        file_key = (
            "<global>"
            if raw_file in ("<global>", "mypy")
            else _rel_file(raw_file, root)
        )
        counts[
            (
                file_key,
                bare.group("code") or "",
                bare.group("msg").strip(),
            )
        ] += 1


def parse_diagnostics(
    output: str, root: Path, stderr: str = ""
) -> tuple[Counter[tuple[str, str, str]], int]:
    counts: Counter[tuple[str, str, str]] = Counter()
    reported = 0
    for text in (output, stderr):
        for raw_line in text.splitlines():
            line = raw_line.strip()
            summary = _SUMMARY_RE.match(line)
            if summary is not None:
                reported = max(reported, int(summary.group(1)))
            _parse_one_line(line, root, counts)
    total = sum(counts.values())
    if reported > total:
        missing = reported - total
        counts[
            ("<unparsed>", "", f"unparsed mypy diagnostics (x{missing})")
        ] += missing
        total += missing
    return counts, total


def _resolve_baseline(root: Path, baseline: Path) -> Path:
    return baseline if baseline.is_absolute() else (root / baseline)


def _load_baseline(path: Path) -> Counter[tuple[str, str, str]]:
    known: Counter[tuple[str, str, str]] = Counter()
    data = json.loads(path.read_text(encoding="utf-8"))
    for entry in data.get("entries", []):
        key = (
            str(entry.get("file", "")),
            str(entry.get("code", "")),
            str(entry.get("message", "")),
        )
        known[key] += 1
    return known


def _report(
    current: Counter[tuple[str, str, str]],
    known: Counter[tuple[str, str, str]],
    total: int,
    returncode: int,
) -> int:
    new_errors = current - known
    new_count = sum(new_errors.values())
    if new_count:
        sys.stderr.write(f"NEW_MYPY_ERRORS ({new_count}):\n")
        for (file, code, msg), count in sorted(new_errors.items()):
            suffix = f" [{code}]" if code else ""
            sys.stderr.write(f"  {file}: {msg}{suffix} (x{count})\n")
        return 1
    if returncode < 0:
        sys.stderr.write(
            f"MYPY_SIGNAL_EXIT: mypy killed by signal {-returncode}\n"
        )
        return 1
    if returncode > 1:
        sys.stderr.write(f"MYPY_FATAL_EXIT: mypy exited with {returncode}\n")
        return returncode
    if returncode != 0 and total == 0:
        sys.stderr.write(
            "MYPY_UNPARSED_FAILURE: mypy exited non-zero without "
            "parseable diagnostics\n"
        )
        return 1
    if total == 0:
        print("MYPY_STATUS: clean (0 errors across src tests scripts)")
    else:
        legacy_count = total - new_count
        print(
            f"MYPY_STATUS: known legacy errors: {legacy_count}; "
            f"new mypy errors: 0 (strict full-tree mypy is NOT clean yet)"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--mypy-bin", required=True)
    parser.add_argument("--baseline", required=True, type=Path)
    parser.add_argument("paths", nargs="+")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    baseline_path = _resolve_baseline(root, args.baseline)
    if not baseline_path.is_file():
        sys.stderr.write(f"error: mypy baseline not found: {baseline_path}\n")
        return 2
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
    if (
        "Traceback (most recent call last)" in proc.stderr
        or "INTERNAL ERROR" in proc.stderr
    ):
        sys.stderr.write("MYPY_INTERNAL_CRASH: mypy crashed during analysis\n")
        return proc.returncode if proc.returncode > 1 else 1
    if not _COMPLETION_RE.search(proc.stdout):
        sys.stderr.write(
            "MYPY_INCOMPLETE_RUN: missing mypy completion summary\n"
        )
        return proc.returncode if proc.returncode > 1 else 1
    current, total = parse_diagnostics(proc.stdout, root, proc.stderr)
    return _report(
        current, _load_baseline(baseline_path), total, proc.returncode
    )


if __name__ == "__main__":
    raise SystemExit(main())
