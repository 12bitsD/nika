"""Command-line composition adapter for the configured daemon."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable, Coroutine, Mapping
from pathlib import Path
from typing import Any, Protocol

from nika.config import _CliEnv, _resolve_db_path

from .lifecycle import ServeSpec, serve_async


class _DbPathResolver(Protocol):
    def __call__(
        self,
        raw_db: str,
        home_dir: Path,
        env: Mapping[str, str] | None = None,
        *,
        config_path: Path | None = None,
    ) -> Path: ...


def cmd_serve(
    ns: argparse.Namespace,
    env: Mapping[str, str],
    *,
    serve_runner: Callable[
        [ServeSpec, Mapping[str, str]], Coroutine[Any, Any, int]
    ] = serve_async,
    db_path_resolver: _DbPathResolver = _resolve_db_path,
) -> int:
    """Parse serve config paths and run the HTTP webhook daemon."""
    repo = Path(ns.repo_root).resolve()
    cli_env = _CliEnv(env)
    home_dir = cli_env.home.root
    raw_config = str(getattr(ns, "config", "") or "").strip()
    config_path = (
        Path(raw_config).expanduser()
        if raw_config
        else home_dir / "config.toml"
    )
    spec = ServeSpec(
        repo=repo,
        db_path=db_path_resolver(
            ns.db, home_dir, env, config_path=config_path
        ),
        cfg_path=Path(
            cli_env.provider_config
            or str(repo / ".local" / "eval_provider.json")
        ),
        home_dir=home_dir,
        extensions_dir=home_dir / "extensions",
        host=str(ns.host or ""),
        port=int(ns.port if ns.port is not None else -1),
        config_path=config_path,
    )
    return asyncio.run(serve_runner(spec, env))
