"""Command-line composition adapter for the configured daemon."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable, Coroutine, Mapping
from pathlib import Path
from typing import Any

from ..ops import _resolve_db_path
from .lifecycle import ServeSpec, serve_async


def cmd_serve(
    ns: argparse.Namespace,
    env: Mapping[str, str],
    *,
    serve_runner: Callable[
        [ServeSpec, Mapping[str, str]], Coroutine[Any, Any, int]
    ] = serve_async,
    db_path_resolver: Callable[[str, Path], Path] = _resolve_db_path,
) -> int:
    """Parse serve config paths and run the HTTP webhook daemon."""
    repo = Path(ns.repo_root).resolve()
    home_dir = Path(env.get("NIKA_HOME", "~/.nika")).expanduser()
    spec = ServeSpec(
        repo=repo,
        db_path=db_path_resolver(ns.db, home_dir),
        cfg_path=Path(
            env.get(
                "NIKA_PROVIDER_CONFIG",
                str(repo / ".local" / "eval_provider.json"),
            )
        ),
        home_dir=home_dir,
        extensions_dir=home_dir / "extensions",
        host=str(ns.host),
        port=int(ns.port),
    )
    return asyncio.run(serve_runner(spec, env))
