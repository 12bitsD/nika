#!/usr/bin/env python3
"""Run specialist-capability RSI benchmark suites (50 cases per specialist)."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from nika.eval.rsi.runner import RunSpec, run_rsi_suite


def main() -> int:
    parser = argparse.ArgumentParser(description="Nika Specialist RSI Eval")
    parser.add_argument("--specialist", default="coder")
    parser.add_argument(
        "--tier",
        choices=("canary", "dev", "holdout", "all"),
        default="canary",
    )
    parser.add_argument("--only", default="")
    parser.add_argument(
        "--baseline", choices=("specialist", "generic"), default="specialist"
    )
    parser.add_argument("--pass-k", type=int, default=1)
    parser.add_argument("--short-circuit-judge", action="store_true")
    parser.add_argument("--concurrency", type=int, default=6)
    parser.add_argument("--tag", default="rsi_run")
    parser.add_argument("--resume", default="")
    parser.add_argument("--compare-dir", default="")
    args = parser.parse_args()
    only = tuple(x.strip() for x in args.only.split(",") if x.strip())
    spec = RunSpec(
        repo_root=Path(__file__).resolve().parent.parent,
        specialist=str(args.specialist),
        tier=str(args.tier),
        only=only,
        baseline=str(args.baseline),
        pass_k=max(1, int(args.pass_k)),
        short_circuit_judge=bool(args.short_circuit_judge),
        concurrency=max(1, int(args.concurrency)),
        tag=str(args.tag),
        resume_dir=str(args.resume),
        compare_dir=str(args.compare_dir),
    )
    asyncio.run(run_rsi_suite(spec))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
