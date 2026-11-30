"""Config-driven external MCP server allowlist bridge to nextloop ToolConfig.

Spec / Ownership:
- Translates NikaConfig.mcp_servers ([mcp.<name>] entries) into nextloop
  ToolConfig(driver='mcp', ...) descriptors strictly filtered by a specialist's
  configured MCP allowlist.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence

from nextloop import ToolConfig

from .config import McpServerConfig

logger = logging.getLogger(__name__)


def build_nextloop_mcp_configs(
    servers: Mapping[str, McpServerConfig],
    *,
    allowed_names: Sequence[str],
) -> tuple[ToolConfig, ...]:
    """Build nextloop MCP ToolConfigs strictly filtered by allowed_names."""
    configs: list[ToolConfig] = []
    seen: set[str] = set()
    for name in allowed_names:
        if name in seen or name not in servers:
            continue
        seen.add(name)
        srv = servers[name]
        if not srv.command:
            if srv.target:
                logger.warning(
                    "Skipping target-only MCP entry '%s': a command is "
                    "required",
                    name,
                )
            continue
        configs.append(
            ToolConfig(
                driver="mcp",
                target=srv.target,
                command=srv.command,
                namespace=srv.name,
                timeout_seconds=srv.timeout_seconds,
            )
        )
    return tuple(configs)
