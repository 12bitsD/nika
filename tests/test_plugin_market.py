from __future__ import annotations

import base64
import hashlib
import io
import json
import tarfile
import tomllib
from pathlib import Path

import httpx
import pytest

from nika.skills.plugin_convert import ConversionManager
from nika.skills.plugin_market import PluginMarket
from nika.skills.plugin_types import PackageSnapshot
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app


def _index(path: Path) -> Path:
    target = path / "index.json"
    target.write_text(
        json.dumps(
            {
                "format": 1,
                "title": {"zh-CN": "测试市场"},
                "plugins": [
                    {
                        "name": "demo-mcp",
                        "title": "Demo MCP",
                        "versions": [
                            {"version": "1.0.0", "source": {"type": "npm"}}
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return target


def _mcp_snapshot() -> PackageSnapshot:
    return PackageSnapshot(
        "demo-mcp",
        "1.0.0",
        {"mcpServers": {"demo": {"command": "node", "args": ["server.js"]}}},
        {"package.json": b"{}", "server.js": b"console.log('ok')"},
    )


def _skill_snapshot() -> PackageSnapshot:
    return PackageSnapshot(
        "demo-skill",
        "1.0.0",
        {},
        {
            "package.json": b"{}",
            "skills/demo/SKILL.md": (
                b"---\nname: demo-skill\ndescription: Test skill\n---\n\nUse demo.\n"
            ),
            "skills/demo/reference.txt": b"reference\n",
            "skills/demo/pixel.png": b"\x89PNG\r\n\x1a\n",
        },
    )


async def test_market_source_and_index(tmp_path: Path) -> None:
    source = _index(tmp_path)
    market = PluginMarket(tmp_path / "home")

    assert market.add_source(str(source)) == [str(source)]
    payload = await market.market(str(source))

    assert payload["title"] == "测试市场"
    assert payload["plugins"][0]["name"] == "demo-mcp"
    assert payload["plugins"][0]["version"] == "1.0.0"


def test_mcp_conversion_preserves_existing_config(tmp_path: Path) -> None:
    manager = ConversionManager(tmp_path)
    config = tmp_path / "config.toml"
    config.write_text(
        '[models.kimi]\nmodel_id = "k3.1-pro"\n\n'
        '[specialists.main]\nmodel = "kimi"\nmcp = ["existing"]\n',
        encoding="utf-8",
    )

    review = manager.review(_mcp_snapshot())
    result = manager.install(review["plan_id"], ["main", "coder"])

    assert result["namespace"] == "demo_mcp"
    parsed = tomllib.loads(config.read_text(encoding="utf-8"))
    assert parsed["models"]["kimi"]["model_id"] == "k3.1-pro"
    assert parsed["specialists"]["main"]["model"] == "kimi"
    assert parsed["specialists"]["main"]["mcp"] == ["demo_mcp", "existing"]
    assert parsed["specialists"]["coder"]["mcp"] == ["demo_mcp"]
    assert parsed["mcp"]["demo_mcp"]["command"] == ["node", "server.js"]


def test_skill_conversion_installs_static_assets(tmp_path: Path) -> None:
    manager = ConversionManager(tmp_path)

    review = manager.review(_skill_snapshot())
    result = manager.install(review["plan_id"], ["main"])

    assert result["skill"] == "demo-skill"
    assert (tmp_path / "skills" / "demo-skill" / "reference.txt").is_file()
    assert (
        (tmp_path / "skills" / "demo-skill" / "pixel.png")
        .read_bytes()
        .startswith(b"\x89PNG")
    )


def test_dynamic_host_is_not_converted(tmp_path: Path) -> None:
    snapshot = PackageSnapshot(
        "host-ui",
        "1.0.0",
        {"dsh.client": {"entry": "client.js"}},
        {"package.json": b"{}", "client.js": b"export {}"},
    )
    manager = ConversionManager(tmp_path)

    review = manager.review(snapshot)

    assert review["kind"] == "native-port-required"
    assert not review["plan_id"]
    with pytest.raises(ValueError, match="不存在"):
        manager.install("missing", ["main"])


async def test_http_inspect_and_install(tmp_path: Path) -> None:
    market = PluginMarket(tmp_path)
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=None,  # type: ignore[arg-type]
            auth=auth,
            plugin_market=market,
        )
    )

    async def _fake_package(*, name: str, version: str) -> PackageSnapshot:
        return _mcp_snapshot()

    market._package = _fake_package  # type: ignore[method-assign]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        source = _index(tmp_path)
        assert (await client.get("/api/plugins/sources")).status_code == 401
        login = await client.post("/auth/login", json={"password": "pw"})
        client.cookies.set("nika_session", login.cookies["nika_session"])
        added = await client.post(
            "/api/plugins/sources", json={"source": str(source)}
        )
        assert added.status_code == 200
        inspected = await client.post(
            "/api/plugins/inspect",
            json={
                "source": str(source),
                "name": "demo-mcp",
                "version": "1.0.0",
            },
        )
        assert inspected.status_code == 200
        plan_id = inspected.json()["plan_id"]
        installed = await client.post(
            "/api/plugins/install", json={"plan_id": plan_id, "roles": ["main"]}
        )
        assert installed.status_code == 200
        assert installed.json()["namespace"] == "demo_mcp"


async def test_npm_download_checks_integrity_and_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "nika.skills.plugin_market._assert_public_dns", lambda _host: None
    )
    archive_buffer = io.BytesIO()
    with tarfile.open(fileobj=archive_buffer, mode="w:gz") as bundle:
        manifest = b'{"mcpServers":{"demo":{"command":"node"}}}'
        info = tarfile.TarInfo("package/package.json")
        info.size = len(manifest)
        bundle.addfile(info, io.BytesIO(manifest))
    archive = archive_buffer.getvalue()
    integrity = base64.b64encode(hashlib.sha512(archive).digest()).decode()
    metadata = {
        "dist": {
            "tarball": "https://registry.npmjs.org/demo-mcp/-/demo-mcp-1.0.0.tgz",
            "integrity": "sha512-" + integrity,
        }
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".tgz"):
            return httpx.Response(200, content=archive)
        if request.url.path == "/":
            return httpx.Response(
                200,
                json={
                    "format": 1,
                    "title": "Test",
                    "plugins": [
                        {
                            "name": "demo-mcp",
                            "versions": [{"version": "1.0.0"}],
                            "metadata": {},
                        }
                    ],
                },
            )
        return httpx.Response(200, json=metadata)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler)
    ) as client:
        market = PluginMarket(tmp_path, http_client=client)
        review = await market.inspect(
            source="https://market.test", name="demo-mcp", version="1.0.0"
        )

    assert review["kind"] == "mcp_stdio"
    assert review["plan_id"]


def test_curated_skill_override_selects_only_requested_skill(
    tmp_path: Path,
) -> None:
    snapshot = _skill_snapshot()
    snapshot.files["skills/other/SKILL.md"] = (
        b"---\nname: other\ndescription: Other\n---\n"
    )
    snapshot.files["host.js"] = b"export {}"
    manager = ConversionManager(tmp_path)

    review = manager.review_override(
        snapshot,
        {"kind": "skill_doc", "skill_path": "skills/demo/SKILL.md"},
    )
    result = manager.install(review["plan_id"], ["main"])

    assert result["skill"] == "demo-skill"
    assert not (tmp_path / "skills" / "other").exists()
