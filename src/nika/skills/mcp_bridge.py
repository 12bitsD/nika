"""Config-driven external MCP server allowlist bridge to nextloop ToolConfig.

Spec / Ownership:
- Translates NikaConfig.mcp_servers ([mcp.<name>] entries) into nextloop
  ToolConfig(driver='mcp' | 'mcp_http', ...) descriptors strictly filtered by a
  specialist's configured MCP allowlist.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from pathlib import Path

from nextloop import ToolConfig

from nika.config import McpServerConfig

logger = logging.getLogger(__name__)


def _resolve_mcp_headers(
    srv: McpServerConfig, env: Mapping[str, str] | None
) -> dict[str, str]:
    if not srv.headers_env or env is None:
        return {}
    raw = str(env.get(srv.headers_env) or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        logger.warning(
            "MCP headers_env for '%s' is not valid JSON; ignoring headers",
            srv.name,
        )
        return {}
    if not isinstance(parsed, Mapping):
        logger.warning(
            "MCP headers_env for '%s' must be a JSON object; ignoring headers",
            srv.name,
        )
        return {}
    return {str(k): str(v) for k, v in parsed.items()}


def build_nextloop_mcp_configs(
    servers: Mapping[str, McpServerConfig],
    *,
    allowed_names: Sequence[str],
    env: Mapping[str, str] | None = None,
    artifact_dir: Path | None = None,
) -> tuple[ToolConfig, ...]:
    """Build nextloop MCP ToolConfigs strictly filtered by allowed_names."""
    configs: list[ToolConfig] = []
    seen: set[str] = set()
    artifacts = str(artifact_dir) if artifact_dir is not None else None
    for name in allowed_names:
        if name in seen or name not in servers:
            continue
        seen.add(name)
        srv = servers[name]
        if srv.url:
            configs.append(
                ToolConfig(
                    driver="mcp_http",
                    url=srv.url,
                    headers=_resolve_mcp_headers(srv, env),
                    artifact_dir=artifacts,
                    namespace=srv.name,
                    timeout_seconds=srv.timeout_seconds,
                )
            )
            continue
        if not srv.command:
            if srv.target:
                logger.warning(
                    "Skipping target-only MCP entry '%s': a command is "
                    "required",
                    name,
                )
            else:
                logger.warning(
                    "Skipping MCP entry '%s': command or url is required",
                    name,
                )
            continue
        configs.append(
            ToolConfig(
                driver="mcp",
                target=srv.target,
                command=srv.command,
                artifact_dir=artifacts,
                namespace=srv.name,
                timeout_seconds=srv.timeout_seconds,
            )
        )
    return tuple(configs)
