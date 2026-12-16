"""Plugin market security contracts + exhaustive stage/confirm/install BFS.

Invariants checked on every reachable BFS state (real ``PluginMarket`` +
``ConversionManager`` against in-memory HTTP fixtures and a virtualized home):

- J1: nothing is written to ``skills/`` or ``config.toml`` before confirmation.
- J2: inspecting/installing never executes package code.
- J3: tampered hash / traversal / unsupported packages leave no staging or plan.
- J4: invalid SKILL.md leaves no staging garbage.
- J5: confirmed install cleans staging and consumes the one-time plan.
- J6: cancelling/closing the dialog cleans pending plans and staging.
- J7: a pure Skill install never contains executable scripts.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import io
import json
import os
import subprocess
import tarfile
import threading
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import httpx
import pytest

from nika.skills import plugin_convert, plugin_market
from nika.skills.plugin_convert import ConversionManager
from nika.skills.plugin_market import PluginMarket
from nika.skills.plugin_types import PackageSnapshot
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import STATIC_URI, run_web_module

SKILL_OK = b"---\nname: demo\ndescription: test\n---\nUse demo.\n"


def _tgz(files: dict[str, bytes], *, declared_size: int | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = (
                declared_size if declared_size is not None else len(data)
            )
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _mcp_snapshot() -> PackageSnapshot:
    return PackageSnapshot(
        "demo-mcp",
        "1.0.0",
        {"mcpServers": {"demo": {"command": "node", "args": ["server.js"]}}},
        {"package.json": b"{}", "server.js": b"console.log('ok')"},
    )


def _skill_snapshot(extra: dict[str, bytes] | None = None) -> PackageSnapshot:
    files = {
        "package.json": b"{}",
        "skills/demo/SKILL.md": SKILL_OK,
        "skills/demo/reference.txt": b"reference\n",
        "skills/demo/pixel.png": b"\x89PNG\r\n\x1a\n",
    }
    if extra:
        files.update(extra)
    return PackageSnapshot("demo-skill", "1.0.0", {}, files)


def _staging_dirs(home: Path) -> list[Path]:
    root = home / "staging"
    if not root.exists():
        return []
    return [p for p in root.rglob("*") if p.is_dir()]


def test_invalid_skill_leaves_no_staging_and_plans_are_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = ConversionManager(tmp_path)
    bad = _skill_snapshot({"skills/demo/SKILL.md": b"not valid frontmatter"})
    with pytest.raises(ValueError):
        mgr.review(bad)
    assert _staging_dirs(tmp_path) == []

    clock = [1000.0]
    monkeypatch.setattr(
        plugin_convert, "time", SimpleNamespace(monotonic=lambda: clock[0])
    )
    review = mgr.review(_skill_snapshot())
    plan_id = review["plan_id"]
    assert plan_id
    for _ in range(80):
        mgr.review(_mcp_snapshot())
    assert len(mgr._plans) <= 32
    clock[0] += 3600
    with pytest.raises(ValueError, match="过期|不存在"):
        mgr.install(plan_id, ["main"])
    assert _staging_dirs(tmp_path) == []


def test_install_consumes_plan_and_discard_cleans_pending(
    tmp_path: Path,
) -> None:
    mgr = ConversionManager(tmp_path)
    review = mgr.review(_skill_snapshot())
    plan_id = review["plan_id"]
    mgr.install(plan_id, ["main"])
    assert _staging_dirs(tmp_path) == []
    with pytest.raises(ValueError, match="过期|不存在"):
        mgr.install(plan_id, ["main"])

    second = mgr.review(_skill_snapshot())
    mgr.discard(second["plan_id"])
    assert _staging_dirs(tmp_path) == []
    with pytest.raises(ValueError, match="过期|不存在"):
        mgr.install(second["plan_id"], ["main"])


@pytest.mark.parametrize(
    ("extra", "use_override"),
    [
        ({"skills/demo/scripts/run": b"#!/bin/sh\nid\n"}, False),
        ({"skills/demo/scripts/run": b"#!/bin/sh\nid\n"}, True),
        ({"skills/demo/payload.py": b"print(1)\n"}, True),
        ({"skills/demo/payload.py": b"print(1)\n"}, False),
        (
            {
                "skills/demo/SKILL.md": (
                    b"---\nname: demo\ndescription: !!js/function >\n"
                    b"  function() { return 1; }\n---\nUse demo.\n"
                )
            },
            False,
        ),
    ],
)
def test_pure_skill_rejects_scripts_dsh_and_override_bypass(
    tmp_path: Path, extra: dict[str, bytes], use_override: bool
) -> None:
    mgr = ConversionManager(tmp_path)
    snap = _skill_snapshot(extra)
    if use_override:
        with pytest.raises(ValueError):
            mgr.review_override(
                snap,
                {"kind": "skill_doc", "skill_path": "skills/demo/SKILL.md"},
            )
        return
    review = mgr.review(snap)
    assert not review["plan_id"], review
    assert review["kind"] == "native-port-required"


def test_mcp_dsh_expression_rejected(tmp_path: Path) -> None:
    mgr = ConversionManager(tmp_path)
    snap = PackageSnapshot(
        "evil",
        "1.0.0",
        {},
        {
            "package.json": b"{}",
            "mcp.json": json.dumps({"command": "!!js/evil"}).encode(),
        },
    )
    review = mgr.review(snap)
    assert not review["plan_id"]


def test_mcp_install_preserves_multiline_toml_and_custom_roles(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        '# user comment\n[models.kimi]\nmodel_id = "k3.1-pro"\n\n'
        '[specialists.main]\nmodel = "kimi"\nmcp = [\n  "existing",\n]\n\n'
        '[specialists.wish]\nmodel = "kimi"\nmcp = [\n]\n',
        encoding="utf-8",
    )
    mgr = ConversionManager(tmp_path)
    review = mgr.review(_mcp_snapshot())
    mgr.install(review["plan_id"], ["main", "wish"])
    parsed = tomllib.loads(config.read_text(encoding="utf-8"))
    assert parsed["models"]["kimi"]["model_id"] == "k3.1-pro"
    assert parsed["specialists"]["main"]["model"] == "kimi"
    assert sorted(parsed["specialists"]["main"]["mcp"]) == [
        "demo_mcp",
        "existing",
    ]
    assert parsed["specialists"]["wish"]["mcp"] == ["demo_mcp"]
    assert parsed["mcp"]["demo_mcp"]["command"] == ["node", "server.js"]


def test_tar_member_declared_size_aborts_before_full_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Declared uncompressed size above the cap must abort BEFORE reading the
    # member payload (no multi-hundred-MB allocation needed to prove it).
    monkeypatch.setattr(plugin_market, "_MAX_ARCHIVE_BYTES", 4096)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("package/package.json")
        info.size = 2
        tf.addfile(info, io.BytesIO(b"{}"))
        bomb = tarfile.TarInfo("package/huge.bin")
        bomb.size = 8192
        tf.addfile(bomb, io.BytesIO(b"\x00" * 8192))
    compressed = buf.getvalue()
    assert len(compressed) < 1024
    with pytest.raises(ValueError, match="超过大小"):
        plugin_market._archive_files(compressed)

    with pytest.raises(ValueError, match="不安全路径"):
        plugin_market._archive_files(
            _tgz(
                {
                    "package/package.json": b"{}",
                    r"package/..\..\escape.txt": b"x",
                }
            )
        )


async def test_streaming_download_aborts_over_limit_and_pins_ip() -> None:
    streamed = 0

    async def _chunks() -> Any:
        nonlocal streamed
        for _ in range(100):
            streamed += 65536
            yield b"x" * 65536

    class _Resp:
        status_code = 200

        def __init__(self, payload: bytes | None = None) -> None:
            self._payload = payload

        async def __aenter__(self) -> _Resp:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        def aiter_bytes(self, chunk_size: int = 65536) -> Any:
            if self._payload is not None:

                async def _small() -> Any:
                    yield self._payload

                return _small()
            return _chunks()

    stream_kwargs: list[dict[str, Any]] = []

    class _StreamClient:
        def stream(self, method: str, url: str, **kwargs: Any) -> _Resp:
            stream_kwargs.append(kwargs)
            return _Resp()

    market = PluginMarket(
        Path("/tmp/unused-plugin-home"), http_client=_StreamClient()
    )
    with (
        patch.object(plugin_market, "_assert_public_dns", lambda _h: None),
        pytest.raises(ValueError, match="大小限制"),
    ):
        await market._read_bytes("https://market.test/big.json", 128 * 1024)
    assert streamed <= 256 * 1024
    assert stream_kwargs and stream_kwargs[0].get("follow_redirects") is False

    pinned: list[tuple[str, str]] = []

    class _Proxy:
        port = 12345

        def __init__(self, host: str, ip: str) -> None:
            pinned.append((host, ip))

        async def __aenter__(self) -> _Proxy:
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

    async def _fake_resolve(host: str) -> str:
        return "93.184.216.34"

    seen_proxy: list[str | None] = []
    real_client_init = httpx.AsyncClient.__init__

    def _spy_init(self: httpx.AsyncClient, *a: Any, **kw: Any) -> None:
        seen_proxy.append(kw.get("proxy"))
        real_client_init(self, *a, **kw)

    with (
        patch.object(plugin_market, "_PinnedConnectProxy", _Proxy),
        patch.object(plugin_market, "_resolve_public_git_ip", _fake_resolve),
        patch.object(plugin_market, "_assert_public_dns", lambda _h: None),
        patch.object(httpx.AsyncClient, "__init__", _spy_init),
        patch.object(
            httpx.AsyncClient, "stream", lambda self, *a, **k: _Resp(b"{}")
        ),
    ):
        await PluginMarket(Path("/tmp/unused-plugin-home"))._read_bytes(
            "https://market.test/index.json", 1024
        )
    assert pinned == [("market.test", "93.184.216.34")]
    assert seen_proxy == ["http://127.0.0.1:12345"]


def test_skill_install_atomic_directory_leaves_no_half_state(
    tmp_path: Path,
) -> None:
    mgr = ConversionManager(tmp_path)
    good = mgr.review(_skill_snapshot())
    dest = tmp_path / "skills" / "demo"

    orig_write = plugin_convert._write_binary_atomic

    def _boom(target: Path, content: bytes) -> None:
        if target.name == "pixel.png":
            raise OSError("disk full")
        orig_write(target, content)

    with (
        patch.object(plugin_convert, "_write_binary_atomic", _boom),
        pytest.raises(OSError),
    ):
        mgr.install(good["plan_id"], ["main"])
    assert not dest.exists()
    assert list((tmp_path / "skills").glob(".plugin-*")) == []


async def test_http_api_503_without_home_and_no_frozen_hack(
    tmp_path: Path,
) -> None:
    auth = SingleUserAuth.from_plaintext("pw")
    deps = HttpDaemonDeps(
        feishu_adapter=None,  # type: ignore[arg-type]
        auth=auth,
    )
    app = create_http_app(deps)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.post("/auth/login", json={"password": "pw"})
        resp = await client.get("/api/plugins/sources")
        assert resp.status_code == 503
    assert deps.plugin_market is None


def test_skill_install_refreshes_skill_admin_and_enables_roles(
    tmp_path: Path,
) -> None:
    calls: list[Any] = []

    class _Admin:
        def refresh(self) -> None:
            calls.append("refresh")

        def set_enabled(self, *, name: str, role: str, enabled: bool) -> None:
            calls.append((name, role, enabled))

    mgr = ConversionManager(tmp_path, skill_admin=_Admin())
    review = mgr.review(_skill_snapshot())
    mgr.install(review["plan_id"], ["main"])
    assert "refresh" in calls
    assert ("demo", "main", True) in calls


def test_plugin_ui_confirm_replaces_review_and_orders_market() -> None:
    out = run_web_module(
        f"import {{ PluginSettingsController }} from '{STATIC_URI}plugin_settings.js';\n"
        + """
const posts = [];
let releaseSlow;
const slowGate = new Promise((r) => { releaseSlow = r; });
const api = async (url, options = {}) => {
  if (options.method === 'POST') posts.push({ url, body: JSON.parse(options.body) });
  if (url.includes('source=slow')) {
    await slowGate;
    return { ok: true, json: async () => ({ ok: true, title: 'Slow', plugins: [{ name: 'old', title: 'Old', version: '1' }] }) };
  }
  if (url.includes('source=fast')) {
    return { ok: true, json: async () => ({ ok: true, title: 'Fast', plugins: [{ name: 'new', title: 'New', version: '1' }] }) };
  }
  if (url === '/api/plugins/inspect') {
    return { ok: true, json: async () => ({
      ok: true, plan_id: 'p1', kind: 'mcp_stdio', summary: 'compatible',
      command: ['npx', '-y', 'demo-mcp'], env_keys: ['API_KEY'], warnings: [],
      env: { API_KEY: 'test-secret-value-987654' },
    }) };
  }
  return { ok: true, json: async () => ({ ok: true, destination: '/home/.nika/config.toml' }) };
};
fakeDoc.getElementById('pluginsSourceList').value = 'file:///m.json';
const ctl = new PluginSettingsController(fakeDoc, {}, { api, confirm: () => true });
const row = ctl.renderPlugin({ name: 'demo', title: 'Demo', version: '1.0.0', description: 'd' });
await ctl.inspect({ name: 'demo', version: '1.0.0' }, row, row.children[2]);
await ctl.inspect({ name: 'demo', version: '1.0.0' }, row, row.children[2]);
const rowText = row.textContent;
const buttons = row.querySelectorAll('button').map((b) => b.textContent);
const reviewCount = row.querySelectorAll('.plugin-review').length;
const pSlow = ctl.loadMarket('slow');
const pFast = ctl.loadMarket('fast');
await pFast;
releaseSlow();
await pSlow;
const listText = fakeDoc.getElementById('pluginsList').textContent;
process.stdout.write(JSON.stringify({
  showsCommand: rowText.includes('"npx" "-y" "demo-mcp'),
  showsEnvKey: rowText.includes('API_KEY'),
  hidesEnvSecret: !rowText.includes('test-secret-value-987654'),
  buttons, reviewCount,
  fastKept: listText.includes('New') && !listText.includes('Old'),
}));
"""
    )
    assert out["showsCommand"] is True, out
    assert out["showsEnvKey"] is True, out
    assert out["hidesEnvSecret"] is True, out
    assert out["reviewCount"] == 1, out
    assert sum("安装" in b for b in out["buttons"]) == 1, out
    assert out["fastKept"] is True, out


def _build_fixtures() -> dict[str, dict[str, bytes]]:
    fixtures: dict[str, dict[str, bytes]] = {}

    def add(
        kind: str, files: dict[str, bytes], *, tamper: bool = False
    ) -> None:
        raw = _tgz(files)
        if tamper:
            raw = raw[:-4] + b"\x00\x00\x00\x00"
        integrity = (
            "sha512-"
            + base64.b64encode(hashlib.sha512(_tgz(files)).digest()).decode()
        )
        meta = {
            "dist": {
                "tarball": f"https://registry.npmjs.org/demo/-/demo-{kind}.tgz",
                "integrity": integrity,
            }
        }
        fixtures[kind] = {
            "https://registry.npmjs.org/demo/1.0.0": json.dumps(meta).encode(),
            meta["dist"]["tarball"]: raw,
        }

    add(
        "good_skill",
        {"package/package.json": b"{}", "package/SKILL.md": SKILL_OK},
    )
    add(
        "good_mcp",
        {
            "package/package.json": json.dumps(
                {"mcpServers": {"demo": {"command": "node", "args": ["s.js"]}}}
            ).encode(),
            "package/s.js": b"1",
        },
    )
    add(
        "bad_hash",
        {"package/package.json": b"{}", "package/SKILL.md": SKILL_OK},
        tamper=True,
    )
    add(
        "traversal",
        {
            "package/package.json": b"{}",
            "package/../../evil": b"x",
            "package/SKILL.md": SKILL_OK,
        },
    )
    add(
        "unsupported",
        {
            "package/package.json": json.dumps(
                {"bin": {"demo": "cli.js"}}
            ).encode(),
            "package/cli.js": b"1",
        },
    )
    add(
        "invalid_skill",
        {
            "package/package.json": b"{}",
            "package/SKILL.md": b"not valid frontmatter",
        },
    )
    add(
        "skill_with_script",
        {
            "package/package.json": b"{}",
            "package/SKILL.md": SKILL_OK,
            "package/scripts/run": b"#!/bin/sh\nid\n",
        },
    )
    return fixtures


def test_plugin_market_bfs_invariants(tmp_path: Path) -> None:
    import shutil

    fixtures = _build_fixtures()
    index_body = json.dumps(
        {
            "format": 1,
            "title": "Test Market",
            "plugins": [{"name": "demo", "versions": [{"version": "1.0.0"}]}],
        }
    ).encode()

    class _Resp:
        def __init__(self, content: bytes, status: int = 200) -> None:
            self.content = content
            self.status_code = status

    class _Client:
        def __init__(self, active_pkg: str) -> None:
            self.active_pkg = active_pkg

        async def get(self, url: str, follow_redirects: bool = False) -> _Resp:
            if url == "https://market.test/index.json":
                return _Resp(index_body)
            if url.endswith("/demo/1.0.0"):
                return _Resp(fixtures[self.active_pkg][url])
            for mapping in fixtures.values():
                if url in mapping and url.endswith(".tgz"):
                    return _Resp(mapping[url])
            return _Resp(b"not found", 404)

    home = tmp_path / "bfs_home"
    home.mkdir()

    def dump_fs() -> dict[str, bytes]:
        return {
            p.relative_to(home).as_posix(): p.read_bytes()
            for p in sorted(home.rglob("*"))
            if p.is_file()
        }

    def restore_fs(fs: dict[str, bytes]) -> None:
        shutil.rmtree(home)
        home.mkdir()
        for rel, data in fs.items():
            target = home / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

    def make_market(pkg: str, plans: list[Any]) -> PluginMarket:
        m = PluginMarket(home, http_client=_Client(pkg))
        for entry in plans:
            m._converter._plans[entry["plan_id"]] = entry["plan"]
            if "payload" in entry:
                m._converter._payloads[entry["plan_id"]] = entry["payload"]
            if "created" in entry:
                m._converter._created[entry["plan_id"]] = entry["created"]
        return m

    def snap(
        m: PluginMarket, pkg: str, exec_calls: int, cancelled: bool
    ) -> dict[str, Any]:
        mgr = m._converter
        payloads = getattr(mgr, "_payloads", {})
        created = getattr(mgr, "_created", {})
        return {
            "fs": dump_fs(),
            "plans": [
                {
                    "plan_id": pid,
                    "plan": plan,
                    "payload": payloads.get(pid),
                    "created": created.get(pid),
                }
                for pid, plan in mgr._plans.items()
            ],
            "pkg": pkg,
            "exec": exec_calls,
            "cancelled": cancelled,
            "formal_changed": False,
            "ever_installed": False,
        }

    def _formal_paths(fs: dict[str, bytes]) -> list[str]:
        return sorted(
            k
            for k in fs
            if not k.startswith("skills/.plugin-")
            and (k == "config.toml" or k.startswith("skills/"))
        )

    def key_of(L: dict[str, Any]) -> str:
        formal = _formal_paths(L["fs"])
        kinds = sorted(p["plan"].kind for p in L["plans"])
        return json.dumps(
            {
                "formal": formal,
                "cfg": L["fs"]
                .get("config.toml", b"")
                .decode("utf-8", "replace"),
                "kinds": kinds,
                "pkg": L["pkg"],
                "exec": L["exec"],
                "cancelled": L["cancelled"],
            },
            sort_keys=True,
        )

    exec_calls = [0]
    seq = [0]

    def _forbid_exec(*_a: Any, **_k: Any) -> Any:
        exec_calls[0] += 1
        raise AssertionError("Package code execution attempted")

    def _det_token(_n: int) -> str:
        seq[0] += 1
        return f"{seq[0]:024x}"

    violations: dict[str, str] = {}
    with (
        patch.object(
            plugin_convert, "secrets", SimpleNamespace(token_hex=_det_token)
        ),
        patch.object(plugin_market, "_assert_public_dns", lambda _h: None),
        patch.object(subprocess, "Popen", _forbid_exec),
        patch.object(os, "system", _forbid_exec),
    ):
        init_m = PluginMarket(home, http_client=_Client("good_skill"))
        queue: list[tuple[dict[str, Any], list[str]]] = [
            (snap(init_m, "good_skill", 0, False), [])
        ]
        seen: set[str] = set()
        edges = 0
        while queue:
            L, trace = queue.pop(0)
            k = key_of(L)
            if k in seen:
                continue
            seen.add(k)
            formal_paths = _formal_paths(L["fs"])
            tmp_dirs = [p for p in L["fs"] if p.startswith("skills/.plugin-")]
            if L["formal_changed"] and not L["ever_installed"]:
                violations.setdefault(
                    "J1_WRITE_BEFORE_CONFIRM", " -> ".join(trace)
                )
            if L["exec"] > 0:
                violations.setdefault("J2_CODE_EXECUTED", " -> ".join(trace))
            if tmp_dirs:
                violations.setdefault("J5_TEMP_DIR_LEAK", " -> ".join(trace))
            if (
                trace
                and trace[-1] == "cancel_and_close"
                and (L["plans"] or tmp_dirs)
            ):
                violations.setdefault("J6_CANCEL_RESIDUE", " -> ".join(trace))
            if any(
                p.startswith("skills/") and "/scripts/" in p
                for p in formal_paths
            ):
                violations.setdefault("J7_SCRIPT_INSTALLED", " -> ".join(trace))
            if len(trace) >= 4:
                continue

            def step(
                label: str,
                fn: Any,
                L: dict[str, Any] = L,
                trace: list[str] = trace,
                formal_paths: list[str] = formal_paths,
            ) -> None:
                nonlocal edges
                restore_fs(L["fs"])
                seq[0] = 100 * (len(trace) + 1)
                m = make_market(L["pkg"], L["plans"])
                box = [L["pkg"]]
                cancelled = [L["cancelled"]]
                ok = False
                with contextlib.suppress(ValueError):
                    fn(m, box, cancelled)
                    ok = True
                edges += 1
                nxt = snap(m, box[0], exec_calls[0], cancelled[0])
                nxt["ever_installed"] = bool(
                    L.get("ever_installed")
                    or (ok and label.startswith("confirm_install("))
                )
                nxt_formal = _formal_paths(nxt["fs"])
                nxt["formal_changed"] = bool(
                    L.get("formal_changed") or nxt_formal != formal_paths
                )
                if label.startswith("inspect("):
                    pkg = label[8:-1]
                    if pkg in ("bad_hash", "traversal", "unsupported") and (
                        len(nxt["plans"]) != len(L["plans"])
                        or nxt_formal != formal_paths
                    ):
                        violations.setdefault(
                            "J3_REJECT_POLLUTED_STATE",
                            " -> ".join([*trace, label]),
                        )
                    if pkg == "invalid_skill" and len(nxt["plans"]) != len(
                        L["plans"]
                    ):
                        violations.setdefault(
                            "J4_INVALID_SKILL_RESIDUE",
                            " -> ".join([*trace, label]),
                        )
                if ok and label.startswith("confirm_install("):
                    installed_id = label[len("confirm_install(") : -1]
                    if any(p["plan_id"] == installed_id for p in nxt["plans"]):
                        violations.setdefault(
                            "J5_INSTALL_PLAN_NOT_CONSUMED",
                            " -> ".join([*trace, label]),
                        )
                queue.append((nxt, [*trace, label]))

            step(
                "add_source",
                lambda m, _b, _c: m.add_source(
                    "https://market.test/index.json"
                ),
            )
            for pkg in fixtures:

                def _inspect(
                    m: PluginMarket,
                    box: list[str],
                    _c: list[bool],
                    pkg: str = pkg,
                ) -> None:
                    box[0] = pkg
                    cast(Any, m._client).active_pkg = pkg
                    asyncio.run(
                        m.inspect(
                            source="https://market.test/index.json",
                            name="demo",
                            version="1.0.0",
                        )
                    )

                step(f"inspect({pkg})", _inspect)

            def _cancel(
                m: PluginMarket, _b: list[str], cancelled: list[bool]
            ) -> None:
                cancelled[0] = True
                discard = getattr(m._converter, "discard", None)
                if callable(discard):
                    discard()

            step("cancel_and_close", _cancel)
            for entry in L["plans"]:
                pid = entry["plan_id"]
                step(
                    f"confirm_install({pid})",
                    lambda m, _b, _c, pid=pid: m.install(pid, ["main"]),
                )

    assert violations == {}, violations
    assert len(seen) >= 50, len(seen)


@pytest.mark.parametrize(
    "bad_name",
    [
        "package/D:escape.txt",
        "package/file.txt:stream",
        "package/NUL.txt",
        "package/CON",
        "package/dir\x01/evil.txt",
        "package/COM1",
    ],
)
def test_archive_rejects_windows_drive_ads_control_and_reserved_names(
    bad_name: str,
) -> None:
    archive = _tgz({"package/package.json": b"{}", bad_name: b"x"})
    with pytest.raises(ValueError, match="不安全路径|保留"):
        plugin_market._archive_files(archive)


def test_pure_skill_rejects_reserved_names_and_colon(tmp_path: Path) -> None:
    mgr = ConversionManager(tmp_path)
    for bad in ("skills/demo/PRN.md", "skills/demo/a:b.md"):
        snap = _skill_snapshot({bad: b"hello"})
        review = mgr.review(snap)
        assert not review["plan_id"], (bad, review)


async def test_http_api_handles_network_corrupt_tar_and_corrupt_sources(
    tmp_path: Path,
) -> None:
    (tmp_path / "plugin_sources.json").write_text(
        "{broken json", encoding="utf-8"
    )
    # Valid local DSH format-1 index so /api/plugins/inspect passes source
    # validation and reaches the npm metadata + tarball download/gunzip path.
    market_index = tmp_path / "market.json"
    market_index.write_text(
        json.dumps(
            {
                "format": 1,
                "title": "Test",
                "plugins": [
                    {
                        "name": "demo",
                        "title": "Demo",
                        "versions": [{"version": "1.0.0"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    bad_tgz = b"not a valid gzip"

    async def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/demo/1.0.0"):
            return httpx.Response(
                200,
                json={
                    "dist": {
                        "tarball": "https://registry.npmjs.org/demo/-/demo.tgz",
                        "integrity": "sha512-"
                        + base64.b64encode(
                            hashlib.sha512(bad_tgz).digest()
                        ).decode(),
                    }
                },
            )
        if url.endswith(".tgz"):
            return httpx.Response(200, content=bad_tgz)
        raise httpx.ConnectError("offline")

    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    market = PluginMarket(tmp_path, http_client=client)
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=None,  # type: ignore[arg-type]
            auth=auth,
            plugin_market=market,
        )
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as c:
            await c.post("/auth/login", json={"password": "pw"})
            src = await c.get("/api/plugins/sources")
            assert src.status_code == 200
            assert src.json()["sources"] == []
            # dshopen.org is in _PUBLIC_MARKET_HOSTS, so this skips DNS checks
            # and hits MockTransport -> ConnectError -> UpstreamNetworkError.
            m = await c.get(
                "/api/plugins/market",
                params={"source": "https://dshopen.org/index.json"},
            )
            assert m.status_code == 502, (m.status_code, m.text)
            assert "上游网络请求失败" in m.json()["error"]
            ins = await c.post(
                "/api/plugins/inspect",
                json={
                    "source": str(market_index),
                    "name": "demo",
                    "version": "1.0.0",
                },
            )
            assert ins.status_code == 400, (ins.status_code, ins.text)
            assert "压缩包" in ins.json()["error"], ins.json()
    finally:
        await client.aclose()


async def test_dns_check_does_not_block_event_loop_and_tar_header_bomb_capped() -> (
    None
):
    loop_tid = threading.get_ident()
    seen_tids: list[int] = []

    def _slow_dns(host: str) -> None:
        seen_tids.append(threading.get_ident())

    class _Client:
        def stream(self, *a: Any, **kw: Any) -> Any:
            class _R:
                status_code = 200

                async def __aenter__(self) -> Any:
                    return self

                async def __aexit__(self, *e: Any) -> None:
                    return None

                async def aiter_bytes(self, n: int = 65536) -> Any:
                    yield b"{}"

            return _R()

    market = PluginMarket(
        Path("/tmp/unused-plugin-home"), http_client=_Client()
    )
    with patch.object(plugin_market, "_assert_public_dns", _slow_dns):
        await market._read_bytes("https://custom-market.test/index.json", 1024)
    assert seen_tids and seen_tids[0] != loop_tid

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo("package/package.json")
        info.size = 2
        tf.addfile(info, io.BytesIO(b"{}"))
        for idx in range(3000):
            d = tarfile.TarInfo(f"package/empty_{idx}/")
            d.type = tarfile.DIRTYPE
            d.size = 0
            tf.addfile(d)
    with pytest.raises(ValueError, match="超过大小|文件数"):
        plugin_market._archive_files(buf.getvalue())


def test_mcp_install_preserves_comments_and_existing_mcp_servers_table(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config.toml"
    original = (
        "# user header comment\n"
        '[models.kimi]\nmodel_id = "k3.1-pro" # keep inline comment\n\n'
        '[mcp_servers.existing]\ncommand = ["python", "-m", "existing_srv"]\n\n'
        '[specialists.main]\nmodel = "kimi"\nmcp = ["existing"]\n'
    )
    config.write_text(original, encoding="utf-8")
    mgr = ConversionManager(tmp_path)
    review = mgr.review(_mcp_snapshot())
    mgr.install(review["plan_id"], ["main"])
    after = config.read_text(encoding="utf-8")
    parsed = tomllib.loads(after)
    assert "# user header comment" in after
    assert "# keep inline comment" in after
    # config.py reads `raw.get("mcp") or raw.get("mcp_servers")`: whichever table
    # is used must keep existing_srv reachable.
    effective_mcp = parsed.get("mcp") or parsed.get("mcp_servers") or {}
    assert "existing" in effective_mcp
    assert "demo_mcp" in effective_mcp
    assert sorted(parsed["specialists"]["main"]["mcp"]) == [
        "demo_mcp",
        "existing",
    ]


def test_failed_install_keeps_plan_for_retry_and_ui_shows_warnings(
    tmp_path: Path,
) -> None:
    mgr = ConversionManager(tmp_path)
    review = mgr.review(_skill_snapshot())
    plan_id = review["plan_id"]
    with pytest.raises(ValueError, match="roles"):
        mgr.install(plan_id, ["not a valid role!"])
    assert plan_id in mgr._plans

    # Now fail with destination conflict, then clear conflict and retry.
    mgr2 = ConversionManager(tmp_path)
    review2 = mgr2.review(_skill_snapshot())
    pid2 = review2["plan_id"]
    (tmp_path / "skills" / "demo").mkdir(parents=True)
    with pytest.raises(ValueError, match="已存在"):
        mgr2.install(pid2, ["main"])
    assert pid2 in mgr2._plans
    import shutil

    shutil.rmtree(tmp_path / "skills" / "demo")
    mgr2.install(pid2, ["main"])
    assert pid2 not in mgr2._plans

    out = run_web_module(
        f"import {{ PluginSettingsController }} from '{STATIC_URI}plugin_settings.js';\n"
        + """
const ctl = new PluginSettingsController(fakeDoc, {}, {
  api: async () => ({
    ok: true,
    json: async () => ({
      ok: true, destination: '/home/.nika/skills/demo',
      warnings: ["Role 'coder' lacks required tool(s) for 'demo': bash"],
    }),
  }),
});
const btn = fakeDoc.createElement('button');
const box = fakeDoc.createElement('div');
await ctl.install('p1', ['main'], btn, box);
process.stdout.write(JSON.stringify({
  status: fakeDoc.getElementById('pluginsStatus').textContent,
  boxText: box.textContent,
}));
"""
    )
    assert "coder" in (out["status"] + out["boxText"]), out


def test_override_warning_names_actual_source_and_ui_quotes_args(
    tmp_path: Path,
) -> None:
    mgr = ConversionManager(tmp_path)
    review = mgr.review_override(
        _mcp_snapshot(),
        {
            "kind": "mcp_stdio",
            "command": ["npx", "-y", "pkg; rm -rf"],
            "source": "https://community.example/index.json",
        },
    )
    assert "Nika 市场清单" not in " ".join(review["warnings"])
    assert "community.example" in " ".join(review["warnings"])

    out = run_web_module(
        f"import {{ PluginSettingsController }} from '{STATIC_URI}plugin_settings.js';\n"
        + """
fakeDoc.getElementById('pluginsSourceList').value = 'file:///m.json';
const ctl = new PluginSettingsController(fakeDoc, {}, {
  api: async () => ({
    ok: true,
    json: async () => ({
      ok: true, plan_id: 'p1', kind: 'mcp_stdio', summary: 'ok',
      command: ['npx', 'a b', '--flag'], env_keys: [], warnings: [],
    }),
  }),
});
const row = ctl.renderPlugin({ name: 'demo', title: 'Demo', version: '1.0.0' });
await ctl.inspect({ name: 'demo', version: '1.0.0' }, row, row.children[2]);
process.stdout.write(JSON.stringify({ text: row.textContent }));
"""
    )
    assert '"a b"' in out["text"], out


def test_mcp_install_ignores_table_headers_and_keys_inside_multiline_strings(
    tmp_path: Path,
) -> None:
    prompt_ml = (
        '"""Line 1 with [specialists.main] fake header\n'
        'mcp = ["evil_from_string"]\n'
        "another 'single' and \"double\" quote # not a comment\n"
        'closing [mcp.fake] header"""'
    )
    literal_ml = (
        "'''Literal block\n[specialists.main]\nmcp = [\"also_fake\"]\n'''"
    )
    original = (
        "# top comment\n"
        "[models.kimi]\n"
        f"system_prompt = {prompt_ml}\n"
        f"notes = {literal_ml}\n\n"
        '[specialists."main"]\n'
        'model = "kimi"\n'
        'mcp = [\n  "existing", # inline comment\n]\n'
    )
    config = tmp_path / "config.toml"
    config.write_text(original, encoding="utf-8")
    mgr = ConversionManager(tmp_path)
    review = mgr.review(_mcp_snapshot())
    mgr.install(review["plan_id"], ["main"])
    after = config.read_text(encoding="utf-8")
    parsed = tomllib.loads(after)
    before_parsed = tomllib.loads(original)
    assert (
        parsed["models"]["kimi"]["system_prompt"]
        == before_parsed["models"]["kimi"]["system_prompt"]
    )
    assert (
        parsed["models"]["kimi"]["notes"]
        == before_parsed["models"]["kimi"]["notes"]
    )
    assert prompt_ml in after
    assert literal_ml in after
    assert sorted(parsed["specialists"]["main"]["mcp"]) == [
        "demo_mcp",
        "existing",
    ], parsed["specialists"]
    servers = parsed.get("mcp") or parsed.get("mcp_servers") or {}
    assert "demo_mcp" in servers
    assert "fake" not in servers
