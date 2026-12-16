#!/usr/bin/env python3
"""Run real isolated RSI A/B for one Skill proposal ID and backfill skills.json.

Example:
    PYTHONPATH=src python scripts/eval_skill_proposal.py \
        --memory-dir ~/.nika/memory --proposal-id sp_xxxxxxxxxxxx \
        --specialist main --tier canary --max-cases 2
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))


async def _run(
    args: argparse.Namespace,
    *,
    memory_dir: Path,
    cfg_path: Path,
    home_dir: Path | None,
) -> int:
    from nika.eval.runner import (
        build_http_client,
        build_openai_provider,
        load_provider_settings,
    )
    from nika.skills.skill_rsi import run_proposal_rsi_ab

    settings = load_provider_settings(os.environ, cfg_path)
    http = build_http_client(settings)
    provider = build_openai_provider(settings, http)
    try:
        summary = await run_proposal_rsi_ab(
            memory_dir,
            args.proposal_id,
            provider=provider,
            judge_provider=provider,
            repo_root=REPO_ROOT,
            home_dir=home_dir,
            specialist=args.specialist or None,
            tier=args.tier,
            only=tuple(x.strip() for x in args.only.split(",") if x.strip()),
            max_cases=args.max_cases,
        )
    finally:
        await provider.close()
        await http.aclose()
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Skill Proposal RSI A/B")
    parser.add_argument("--memory-dir", required=True)
    parser.add_argument("--proposal-id", required=True)
    parser.add_argument("--specialist", default="")
    parser.add_argument(
        "--tier",
        choices=("canary", "dev", "holdout", "all"),
        default="canary",
    )
    parser.add_argument("--only", default="")
    parser.add_argument("--max-cases", type=int, default=2)
    parser.add_argument("--config", default="")
    parser.add_argument("--home-dir", default="")
    args = parser.parse_args()
    cfg_path = (
        Path(args.config).expanduser()
        if args.config
        else Path.home() / ".nika" / "eval_provider.json"
    )
    home_dir = Path(args.home_dir).expanduser() if args.home_dir else None
    return asyncio.run(
        _run(
            args,
            memory_dir=Path(args.memory_dir).expanduser(),
            cfg_path=cfg_path,
            home_dir=home_dir,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
