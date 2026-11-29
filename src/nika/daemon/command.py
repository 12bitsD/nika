"""Command-line composition adapter for the configured daemon."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable, Coroutine, Mapping
from pathlib import Path
from typing import Any

from ..ops import _CliEnv, _resolve_db_path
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
    cli_env = _CliEnv(env)
    home_dir = cli_env.home.root
    spec = ServeSpec(
        repo=repo,
        db_path=db_path_resolver(ns.db, home_dir),
        cfg_path=Path(
            cli_env.provider_config
            or str(repo / ".local" / "eval_provider.json")
        ),
        home_dir=home_dir,
        extensions_dir=home_dir / "extensions",
        host=str(ns.host or ""),
        port=int(ns.port if ns.port is not None else -1),
    )
    return asyncio.run(serve_runner(spec, env))
