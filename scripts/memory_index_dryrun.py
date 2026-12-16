#!/usr/bin/env python3
"""Read-only dry-run advisor for slimming and indexing MEMORY.md.

Prints per-line classification and a unified diff to stdout; never writes to
MEMORY.md or domains/.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))


def main() -> int:
    from nika.memory.memory_index_advisor import advise_memory_index

    parser = argparse.ArgumentParser(
        description="MEMORY.md dry-run index advisor"
    )
    parser.add_argument("--memory-dir", required=True)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    path = Path(args.memory_dir).expanduser() / "MEMORY.md"
    if not path.is_file():
        print(f"MEMORY.md not found: {path}", file=sys.stderr)
        return 1
    advice = advise_memory_index(path.read_text(encoding="utf-8"))
    if args.json:
        print(
            json.dumps(
                {
                    "stats": dict(advice.stats),
                    "items": [vars(x) for x in advice.items],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    print("== Dry-run stats ==", dict(advice.stats))
    for item in advice.items:
        print(
            f"L{item.line_no:<4} [{item.category}] -> {item.target}: {item.reason}"
        )
    print("\n== Unified diff (dry-run only, nothing written) ==")
    print(advice.unified_diff)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
