"""HTTP MCP configuration and mcp_bridge wiring regression tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
from nextloop import Completed, ToolCall

from nika.config import load_nika_config
from nika.skills.mcp_bridge import build_nextloop_mcp_configs


def _mock_mcp_client(seen: list[dict[str, Any]]) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        seen.append(
            {
                "payload": payload,
                "auth": request.headers.get("authorization", ""),
            }
        )
        if payload.get("method") == "notifications/initialized":
            return httpx.Response(202)
        rid = payload.get("id")
        if payload.get("method") == "initialize":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                    },
                },
            )
        if payload.get("method") == "tools/list":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "tools": [
                            {
                                "name": "ping",
                                "description": "Ping",
                                "inputSchema": {"type": "object"},
                            }
                        ]
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": rid,
                "result": {"content": [{"type": "text", "text": "pong"}]},
            },
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_mcp_http_config_bridge_resolves_secret_headers_and_calls_server(
    tmp_path: Path,
) -> None:
    from nextloop.execute.mcp_http import McpHttpRuntime

    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        '[mcp.remote]\nurl = "https://mcp.example.test/mcp"\n'
        'headers_env = "TEST_MCP_HEADERS_JSON"\ntimeout_seconds = 12.0\n'
        '[mcp.stdio_srv]\ncommand = ["npx", "-y", "mcp-stdio"]\n',
        encoding="utf-8",
    )
    cfg = load_nika_config(cfg_file)
    remote = cfg.mcp_servers["remote"]
    assert remote.url == "https://mcp.example.test/mcp"
    assert remote.headers_env == "TEST_MCP_HEADERS_JSON"
    assert "Bearer" not in cfg_file.read_text(encoding="utf-8")

    artifacts = tmp_path / "attachments" / "mcp"
    configs = build_nextloop_mcp_configs(
        cfg.mcp_servers,
        allowed_names=("remote", "stdio_srv"),
        env={"TEST_MCP_HEADERS_JSON": '{"Authorization":"Bearer secret-tok"}'},
        artifact_dir=artifacts,
    )
    assert len(configs) == 2
    http_cfg, stdio_cfg = configs
    assert http_cfg.driver == "mcp_http"
    assert http_cfg.url == "https://mcp.example.test/mcp"
    assert http_cfg.headers == {"Authorization": "Bearer secret-tok"}
    assert http_cfg.artifact_dir == str(artifacts)
    assert http_cfg.timeout_seconds == 12.0
    assert stdio_cfg.driver == "mcp"
    assert stdio_cfg.command == ("npx", "-y", "mcp-stdio")
    assert stdio_cfg.artifact_dir == str(artifacts)
    assert "secret-tok" not in repr(http_cfg)

    seen: list[dict[str, Any]] = []
    client = _mock_mcp_client(seen)
    runtime = McpHttpRuntime(http_cfg, http_client=client)
    try:
        await runtime.start()
        out = await runtime.execute(
            ToolCall(call_id="c1", name="remote__ping", arguments="{}"),
            {},
            session_id="s1",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        assert isinstance(out, Completed) and out.content == "pong"
        assert all(r["auth"] == "Bearer secret-tok" for r in seen)
    finally:
        await runtime.close()
        await client.aclose()


async def test_serve_runtime_builds_mcp_http_specialist_configs(
    tmp_path: Path,
) -> None:
    from nika.daemon.assembly import build_configured_serve_runtime
    from nika.workspace.extensions import FilesystemExtensionEngine
    from tests.support import REPO_ROOT, build_ledger_store

    home = tmp_path / "home"
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        f'[runtime]\nhome_dir = "{home}"\n'
        f'[specialists.coder]\nmcp = ["remote"]\n'
        '[mcp.remote]\nurl = "https://mcp.example.test/mcp"\n'
        'headers_env = "MCP_HDR_JSON"\n',
        encoding="utf-8",
    )
    cfg = load_nika_config(cfg_file)
    storage = build_ledger_store(tmp_path / "mcp_http.db")
    async with httpx.AsyncClient() as client:
        built = build_configured_serve_runtime(
            repo_root=REPO_ROOT,
            cfg=cfg,
            store=storage.store,
            ledger=storage.ledger,
            extension_engine=FilesystemExtensionEngine(home / "extensions"),
            env={"MCP_HDR_JSON": '{"X-Api-Key":"k123"}'},
            callback_http=client,
        )
        mcp_cfgs = built.specialist_mcp_configs["coder"]
        assert len(mcp_cfgs) == 1
        assert mcp_cfgs[0].driver == "mcp_http"
        assert mcp_cfgs[0].headers == {"X-Api-Key": "k123"}
        assert mcp_cfgs[0].artifact_dir == str(home / "attachments" / "mcp")
    await storage.close()
