"""Adversarial contract tests for the read-only /workspace/* HTTP API."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import sqlite3
import subprocess
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import EventType, NewEvent, SQLiteEventStore

from nika.im.feishu import FeishuAdapter
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth, write_auth_hash
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import assert_process_died

ROUTES = (
    "/workspace",
    "/workspace/tree",
    "/workspace/index",
    "/workspace/file?path=a.py",
    "/workspace/touched",
    "/workspace/git/status",
    "/workspace/git/diff?path=a.py",
    "/workspace/git/log",
)
_HAS_PROC_FD = os.path.isdir("/proc/self/fd")


@asynccontextmanager
async def _ws_env(
    tmp_path: Path,
    *,
    roots: tuple[Path, ...] = (),
    with_auth: bool = True,
    init_store: bool = False,
) -> AsyncIterator[
    tuple[httpx.AsyncClient, httpx.AsyncClient, NikaLedger, Path]
]:
    auth = None
    if with_auth:
        auth_file = write_auth_hash(tmp_path / "auth.json", "pass-123")
        auth = SingleUserAuth.from_file(auth_file)
    db_dir = tmp_path / "db"
    db_dir.mkdir(exist_ok=True)
    ledger = NikaLedger(db_dir / "nika.storage.db")
    store = SQLiteEventStore(str(db_dir / "nika.storage.db")) if init_store else None
    deps = HttpDaemonDeps(
        feishu_adapter=FeishuAdapter(scheduler=None, allowlist=frozenset()),  # type: ignore[arg-type]
        auth=auth,
        ledger=ledger,
        workspace_roots=roots,
    )
    app = create_http_app(deps)
    transport = httpx.ASGITransport(app=app)
    cookie = ""
    if auth is not None:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test.local"
        ) as login_client:
            r = await login_client.post(
                "/auth/login", json={"password": "pass-123"}
            )
            assert r.status_code == 200
            cookie = r.cookies["nika_session"]
    async with (
        httpx.AsyncClient(
            transport=transport, base_url="http://test.local"
        ) as anon,
        httpx.AsyncClient(
            transport=transport,
            base_url="http://test.local",
            cookies={"nika_session": cookie},
        ) as authed,
    ):
        yield anon, authed, ledger, tmp_path
    if store is not None:
        store.close()
    await ledger.close()


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(ws: Path) -> None:
    _git(ws, "init", "-q")
    _git(ws, "config", "user.email", "t@t.local")
    _git(ws, "config", "user.name", "tester")


# ---------------------------------------------------------------- T-AUTH


async def test_auth_required_on_all_routes(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("a = 1\n")
    async with _ws_env(tmp_path, roots=(ws,)) as (anon, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        for suffix in ROUTES:
            resp = await anon.get(f"/api/threads/web:t1{suffix}")
            assert resp.status_code == 401, suffix
            assert resp.json()["error"] == "unauthorized"
            ok = await authed.get(f"/api/threads/web:t1{suffix}")
            assert ok.status_code == 200, suffix
            assert "no-store" in ok.headers["cache-control"]
            assert ok.headers["x-content-type-options"] == "nosniff"


async def test_auth_precedes_traversal_and_poisoned_git(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _init_repo(ws)
    canary = tmp_path / "pwn_canary"
    with (ws / ".git" / "config").open("a") as fh:
        fh.write(f"\n[core]\nfsmonitor = touch {canary}\n")
    async with _ws_env(tmp_path, roots=(ws,)) as (anon, _, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        resp = await anon.get(
            "/api/threads/web%3A..%2F..%2Fetc/workspace/file?path=/etc/passwd"
        )
        assert resp.status_code == 401
        assert not canary.exists()


async def test_forged_cookies_rejected(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, _, _):
        for bad in ("../../etc/passwd", "forged.token.value", ""):
            authed.cookies.set("nika_session", bad)
            for suffix in ROUTES:
                r = await authed.get(f"/api/threads/web:t1{suffix}")
                assert r.status_code == 401


async def test_auth_none_returns_503(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    async with _ws_env(tmp_path, roots=(ws,), with_auth=False) as (
        anon,
        _,
        _,
        _,
    ):
        for suffix in ROUTES:
            r = await anon.get(f"/api/threads/web:t1{suffix}")
            assert r.status_code == 503
            assert r.json()["error"] == "auth_not_configured"


async def test_non_get_methods_return_405(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("keep = 1\n")
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            r = await authed.request(
                method, "/api/threads/web:t1/workspace/file?path=a.py"
            )
            assert r.status_code == 405
        assert (ws / "a.py").read_text() == "keep = 1\n"


# ---------------------------------------------------------------- T-ROOT


async def test_roots_not_configured_is_graceful(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("x = 1\n")
    async with _ws_env(tmp_path, roots=()) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        for suffix in ROUTES:
            r = await authed.get(f"/api/threads/web:t1{suffix}")
            assert r.status_code == 200
            body = r.json()
            assert body["available"] is False
            assert body["reason"] == "roots_not_configured"


async def test_unset_outside_symlink_and_prefix_collision_roots(
    tmp_path: Path,
) -> None:
    app = tmp_path / "app"
    app.mkdir()
    evil = tmp_path / "app-evil"
    evil.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret_outside.txt").write_text("TOP_SECRET_OUTSIDE\n")
    (app / "escape").symlink_to(outside, target_is_directory=True)
    alias = tmp_path / "alias"
    alias.symlink_to(outside, target_is_directory=True)

    async with _ws_env(tmp_path, roots=(app,)) as (_, authed, ledger, _):
        r = await authed.get("/api/threads/web:none/workspace/tree")
        assert r.json()["available"] is False

        r404 = await authed.get("/api/threads/web:missing/workspace/tree")
        assert r404.status_code == 200
        assert r404.json()["available"] is False

        bad_ws = [
            "/etc",
            "/",
            "../outside",
            str(evil),
            str(alias),
            str(app / "escape"),
            str(tmp_path / ".nika"),
        ]
        for idx, raw in enumerate(bad_ws):
            tk = f"web:bad{idx}"
            await ledger.set_thread_workspace(tk, raw)
            resp = await authed.get(f"/api/threads/{tk}/workspace/tree")
            assert resp.status_code == 200, raw
            body = resp.json()
            assert body["available"] is False, raw
            assert "secret_outside" not in resp.text
            assert "passwd" not in resp.text


async def test_query_cannot_override_root_and_relative_ws_works(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repos"
    ws = root / "nika-bot"
    ws.mkdir(parents=True)
    (ws / "visible.py").write_text("ok = True\n")
    async with _ws_env(tmp_path, roots=(root,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:rel", "nika-bot")
        meta = await authed.get("/api/threads/web:rel/workspace")
        assert meta.json()["available"] is True
        assert meta.json()["root_name"] == "nika-bot"

        for q in ("path=/etc", "path=../../etc", "root=/etc&cwd=/"):
            r = await authed.get(f"/api/threads/web:rel/workspace/tree?{q}")
            assert r.status_code in (200, 400, 403)
            assert "visible.py" not in r.text or "root=" in q
            assert "passwd" not in r.text


# ---------------------------------------------------------------- T-PATH


@pytest.mark.parametrize(
    "raw_q",
    [
        "path=%252e%252e%252fsecrets.env",
        "path=%252e%252e%252fetc%252fpasswd",
        "path=a%252f..%252f..%252fb",
        "path=..",
        "path=../a.py",
        "path=a/../b.py",
        "path=..%2fa.py",
        "path=%2e%2e/a.py",
        "path=%2fetc%2fpasswd",
        "path=a%5cb.py",
        "path=C:%5cwin",
        "path=a:b",
        "path=a%00.py",
        "path=a//b.py",
        "path=a/",
        "path=a%0ab",
        "path=a%01b",
        "path=a%7fb",
        "path=" + "a" * 1025,
        "path=" + "a/" * 33 + "a.py",
    ],
)
async def test_invalid_paths_return_400(tmp_path: Path, raw_q: str) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        r = await authed.get(f"/api/threads/web:t1/workspace/file?{raw_q}")
        assert r.status_code == 400, raw_q
        assert r.json()["error"] == "invalid_path"


async def test_32_segments_accepted(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    rel = "/".join(["d"] * 31 + ["leaf.py"])
    target = ws / rel
    target.parent.mkdir(parents=True)
    target.write_text("deep = 32\n")
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        r = await authed.get(
            "/api/threads/web:t1/workspace/file", params={"path": rel}
        )
        assert r.status_code == 200
        assert r.json()["lines"] == ["deep = 32"]


@pytest.mark.parametrize(
    "rel",
    [
        ".env",
        ".ENV",
        ".env.local",
        ".ENV.production",
        "cert.pem",
        "server.KEY",
        "id_rsa",
        ".ssh/id_ed25519",
        "secrets.env",
        "secrets.toml",
        "credentials.json",
        "nika.storage.db",
        "nika.storage.db-wal",
        ".git/config",
        ".NIKA/config.toml",
        "node_modules/x/index.js",
        "__pycache__/m.pyc",
        ".hg/hgrc",
        ".svn/entries",
        "sub/.env",
    ],
)
async def test_sensitive_paths_return_403(tmp_path: Path, rel: str) -> None:
    ws = tmp_path / "ws"
    target = ws / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("dummy-canary-content\n")
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        for suffix in ("/workspace/file", "/workspace/git/diff"):
            r = await authed.get(
                f"/api/threads/web:t1{suffix}", params={"path": rel}
            )
            assert r.status_code == 403, (suffix, rel)
            assert r.json()["error"] == "path_denied"
            assert "dummy-canary-content" not in r.text


async def test_tree_and_index_omit_sensitive_names(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    for name in (".env", ".git", "node_modules", "__pycache__", ".ssh"):
        (ws / name).mkdir()
    (ws / "visible.py").write_text("v = 1\n")
    (ws / "src").mkdir()
    (ws / "src" / "app.py").write_text("a = 1\n")
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        r = await authed.get("/api/threads/web:t1/workspace/tree")
        names = [e["name"] for e in r.json()["entries"]]
        assert names == ["src", "visible.py"]
        idx = await authed.get("/api/threads/web:t1/workspace/index")
        assert idx.json()["files"] == ["src/app.py", "visible.py"]


# ------------------------------------------------------------------ T-FS


async def test_symlinks_hardlinks_fifo_socket_blocked(short_tmp: Path) -> None:
    tmp_path = short_tmp
    ws = tmp_path / "ws"
    ws.mkdir()
    outside_dir = tmp_path / "outside_etc"
    outside_dir.mkdir()
    (outside_dir / "passwd").write_text("OUTSIDE_SECRET_BODY\n")
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("OUTSIDE_SECRET_BODY\n")
    (ws / "real.txt").write_text("real\n")
    (ws / "out_link").symlink_to(outside)
    (ws / "in_link").symlink_to(ws / "real.txt")
    (ws / "dir_link").symlink_to(outside_dir, target_is_directory=True)
    os.link(outside, ws / "hard.txt")
    os.mkfifo(ws / "pipe")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(ws / "sock"))
    try:
        async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
            await ledger.set_thread_workspace("web:t1", str(ws))
            for rel in (
                "out_link",
                "in_link",
                "dir_link/passwd",
                "hard.txt",
                "pipe",
                "sock",
            ):
                t0 = time.monotonic()
                r = await authed.get(
                    "/api/threads/web:t1/workspace/file", params={"path": rel}
                )
                assert r.status_code == 403, rel
                assert time.monotonic() - t0 < 1.0, rel
                assert "OUTSIDE_SECRET_BODY" not in r.text
                assert "root:" not in r.text
            tree = await authed.get("/api/threads/web:t1/workspace/tree")
            names = [e["name"] for e in tree.json()["entries"]]
            assert names == ["real.txt"]
    finally:
        sock.close()


async def test_binary_oversize_and_invalid_utf8(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "bin.dat").write_bytes(b"hello\x00world")
    with (ws / "big.txt").open("wb") as fh:
        fh.truncate(2 * 1024 * 1024 + 1)
    (ws / "latin.py").write_bytes(b"x = '\xff'\n")
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        r_bin = await authed.get(
            "/api/threads/web:t1/workspace/file?path=bin.dat"
        )
        assert r_bin.status_code == 415
        r_big = await authed.get(
            "/api/threads/web:t1/workspace/file?path=big.txt"
        )
        assert r_big.status_code == 413
        r_lat = await authed.get(
            "/api/threads/web:t1/workspace/file?path=latin.py"
        )
        assert r_lat.status_code == 200
        assert "\ufffd" in r_lat.json()["lines"][0]


async def test_toctou_symlink_swap_race_never_leaks(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    race = ws / "race"
    bak = ws / "bak"
    race.mkdir(parents=True)
    (race / "real.txt").write_text("SAFE_CONTENT\n")
    stop = threading.Event()

    def _swapper() -> None:
        while not stop.is_set():
            try:
                os.rename(race, bak)
                os.symlink("/etc", race)
                os.unlink(race)
                os.rename(bak, race)
            except OSError:
                pass

    worker = threading.Thread(target=_swapper, daemon=True)
    worker.start()
    try:
        async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
            await ledger.set_thread_workspace("web:t1", str(ws))
            urls = [
                "/api/threads/web:t1/workspace/file?path=race/passwd",
                "/api/threads/web:t1/workspace/file?path=race/real.txt",
            ] * 50
            resps = await asyncio.gather(*(authed.get(u) for u in urls))
            for r in resps:
                assert r.status_code in (200, 400, 403, 404)
                assert "root:" not in r.text
    finally:
        stop.set()
        worker.join(timeout=3.0)


async def test_no_fd_leaks_over_mixed_requests(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "ok.py").write_text("x = 1\n")
    (ws / "link").symlink_to(ws / "ok.py")
    if not _HAS_PROC_FD:
        pytest.skip("/proc/self/fd unavailable")
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        before = len(os.listdir("/proc/self/fd"))
        urls = [
            "/api/threads/web:t1/workspace/file?path=ok.py",
            "/api/threads/web:t1/workspace/file?path=link",
            "/api/threads/web:t1/workspace/file?path=.env",
            "/api/threads/web:t1/workspace/file?path=missing/x.py",
            "/api/threads/web:t1/workspace/tree",
        ] * 20
        resps = await asyncio.gather(*(authed.get(u) for u in urls))
        assert all(r.status_code in (200, 403, 404) for r in resps)
        after = len(os.listdir("/proc/self/fd"))
        assert after - before <= 1


# ---------------------------------------------------------------- T-PAGE


async def test_line_paging_and_invalid_params(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    expected = [f"line {i}" for i in range(1, 1201)]
    (ws / "big.py").write_text("\n".join(expected) + "\n")
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        collected: list[str] = []
        for off in (1, 501, 1001):
            r = await authed.get(
                "/api/threads/web:t1/workspace/file",
                params={"path": "big.py", "offset": off, "limit": 500},
            )
            body = r.json()
            assert r.status_code == 200
            assert body["total_lines"] == 1200
            assert len(body["lines"]) <= 500
            assert body["truncated"] is (off < 1001)
            collected.extend(body["lines"])
        assert collected == expected

        beyond = await authed.get(
            "/api/threads/web:t1/workspace/file?path=big.py&offset=99999"
        )
        assert beyond.status_code == 200
        assert beyond.json()["lines"] == []
        assert beyond.json()["next_offset"] is None

        clamped = await authed.get(
            "/api/threads/web:t1/workspace/file?path=big.py&limit=99999999"
        )
        assert len(clamped.json()["lines"]) == 500

        for q in (
            "offset=-5",
            "offset=abc",
            "offset=1.5",
            "limit=-1",
            "limit=0",
        ):
            bad = await authed.get(
                f"/api/threads/web:t1/workspace/file?path=big.py&{q}"
            )
            assert bad.status_code == 400, q


async def test_byte_cap_resumes_on_exact_line_boundary(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    expected = [f"{i:04d}:" + "x" * 1020 for i in range(1, 401)]
    (ws / "wide.txt").write_text("\n".join(expected) + "\n")
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        collected: list[str] = []
        offset = 1
        pages = 0
        while True:
            r = await authed.get(
                "/api/threads/web:t1/workspace/file",
                params={"path": "wide.txt", "offset": offset, "limit": 500},
            )
            body = r.json()
            pages += 1
            assert sum(len(x) for x in body["lines"]) <= 128 * 1024
            if body["next_offset"] is None:
                assert body["truncated"] is False
                collected.extend(body["lines"])
                break
            assert body["truncated"] is True
            assert body["truncated_by"] == "bytes"
            assert body["next_offset"] == offset + len(body["lines"])
            collected.extend(body["lines"])
            offset = body["next_offset"]
        assert pages >= 3
        assert collected == expected


async def test_tree_caps_at_500_entries_deterministically(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    wide = ws / "wide_dir"
    wide.mkdir(parents=True)
    for i in range(600):
        (wide / f"f{i:03d}.txt").write_text("x\n")
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        ra = await authed.get(
            "/api/threads/web:t1/workspace/tree?path=wide_dir"
        )
        rb = await authed.get(
            "/api/threads/web:t1/workspace/tree?path=wide_dir"
        )
        a = ra.json()
        b = rb.json()
        assert len(a["entries"]) == 500
        assert a["truncated"] is True
        assert a["entries"] == b["entries"]
        root_resp = await authed.get("/api/threads/web:t1/workspace/tree")
        root = root_resp.json()
        assert root["entries"][0]["kind"] == "dir"


# ----------------------------------------------------------------- T-GIT


async def test_poisoned_git_config_never_executes(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _init_repo(ws)
    (ws / "a.py").write_text("a = 1\n")
    _git(ws, "add", "a.py")
    _git(ws, "commit", "-qm", "init")
    (ws / "a.py").write_text("a = 2\n")

    canary = tmp_path / "pwned_canary"
    hooks = ws / ".git" / "hooks"
    for hook in ("pre-status", "post-index-change", "pre-diff"):
        hp = hooks / hook
        hp.write_text(f"#!/bin/sh\ntouch {canary}\n")
        hp.chmod(0o755)
    with (ws / ".git" / "config").open("a") as fh:
        fh.write(
            f"\n[core]\npager = touch {canary}\n"
            f"fsmonitor = touch {canary}\n"
            f"sshCommand = touch {canary}\n"
            f'[diff]\nexternal = /bin/sh -c "touch {canary}"\n'
            f"[credential]\nhelper = !touch {canary}\n"
        )
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        for suffix in (
            "/workspace/git/status",
            "/workspace/git/diff?path=a.py",
            "/workspace/git/log",
        ):
            r = await authed.get(f"/api/threads/web:t1{suffix}")
            assert r.status_code == 200
            assert not canary.exists()


async def test_git_info_attributes_degrades_gracefully(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _init_repo(ws)
    (ws / "a.py").write_text("a = 1\n")
    _git(ws, "add", "a.py")
    _git(ws, "commit", "-qm", "init")
    canary = tmp_path / "attr_canary"
    info = ws / ".git" / "info"
    info.mkdir(exist_ok=True)
    (info / "attributes").write_text("*.py filter=evil diff=evil\n")
    with (ws / ".git" / "config").open("a") as fh:
        fh.write(
            f'\n[filter "evil"]\nclean = touch {canary}\n'
            f'[diff "evil"]\ntextconv = touch {canary}\n'
        )
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        for suffix in (
            "/workspace/git/status",
            "/workspace/git/diff?path=a.py",
        ):
            r = await authed.get(f"/api/threads/web:t1{suffix}")
            assert r.status_code == 200
            body = r.json()
            assert body["degraded"] is True
            assert body["degraded_reason"] == "custom_git_attributes"
            assert not canary.exists()


async def test_tracked_gitattributes_textconv_not_executed(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _init_repo(ws)
    (ws / ".gitattributes").write_text("*.py diff=evil filter=evil\n")
    (ws / "a.py").write_text("a = 1\n")
    _git(ws, "add", ".")
    _git(ws, "commit", "-qm", "init")
    (ws / "a.py").write_text("a = 2\n")
    canary = tmp_path / "textconv_canary"
    with (ws / ".git" / "config").open("a") as fh:
        fh.write(
            f'\n[diff "evil"]\ntextconv = /bin/sh -c "touch {canary}"\n'
            f'[filter "evil"]\nclean = /bin/sh -c "touch {canary}"\n'
        )
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        r = await authed.get("/api/threads/web:t1/workspace/git/diff?path=a.py")
        assert r.status_code == 200
        assert "-a = 1" in r.json()["patch"]
        assert not canary.exists()


async def test_gitdir_outside_root_and_symlink_degrade(
    tmp_path: Path,
) -> None:
    outside_git = tmp_path / "outside-gitdir"
    outside_git.mkdir()
    (outside_git / "HEAD").write_text("ref: refs/heads/main\n")
    for mode in ("file", "symlink"):
        ws = tmp_path / f"ws_{mode}"
        ws.mkdir()
        if mode == "file":
            (ws / ".git").write_text(f"gitdir: {outside_git}\n")
        else:
            (ws / ".git").symlink_to(outside_git, target_is_directory=True)
        async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
            await ledger.set_thread_workspace("web:t1", str(ws))
            r = await authed.get("/api/threads/web:t1/workspace/git/status")
            assert r.status_code == 200
            body = r.json()
            assert body["degraded"] is True
            assert body["degraded_reason"] in (
                "gitdir_outside_root",
                "git_symlink_untrusted",
            )
            assert body["files"] == []


async def test_git_status_never_creates_index_lock(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _init_repo(ws)
    (ws / "a.py").write_text("a = 1\n")
    _git(ws, "add", "a.py")
    _git(ws, "commit", "-qm", "init")
    (ws / "a.py").write_text("a = 2\n")
    index = ws / ".git" / "index"
    before = index.stat()
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        for _ in range(5):
            r = await authed.get("/api/threads/web:t1/workspace/git/status")
            assert r.status_code == 200
            assert not (ws / ".git" / "index.lock").exists()
    after = index.stat()
    assert (before.st_ino, before.st_mtime_ns) == (
        after.st_ino,
        after.st_mtime_ns,
    )


async def test_unborn_head_non_git_and_full_git_workflow(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        non_git_res = await authed.get(
            "/api/threads/web:t1/workspace/git/status"
        )
        non_git = non_git_res.json()
        assert non_git["is_repo"] is False
        assert non_git["files"] == []

        _init_repo(ws)
        (ws / "new.py").write_text("hello = 1\n")
        unborn_st_res = await authed.get(
            "/api/threads/web:t1/workspace/git/status"
        )
        unborn_st = unborn_st_res.json()
        assert unborn_st["unborn"] is True
        assert [f["path"] for f in unborn_st["files"]] == ["new.py"]
        unborn_log_res = await authed.get(
            "/api/threads/web:t1/workspace/git/log"
        )
        unborn_log = unborn_log_res.json()
        assert unborn_log["unborn"] is True
        assert unborn_log["commits"] == []
        untracked_diff_res = await authed.get(
            "/api/threads/web:t1/workspace/git/diff?path=new.py"
        )
        untracked_diff = untracked_diff_res.json()
        assert untracked_diff["kind"] == "untracked"
        assert "+hello = 1" in untracked_diff["patch"]

        _git(ws, "add", "new.py")
        staged_unborn_res = await authed.get(
            "/api/threads/web:t1/workspace/git/diff?path=new.py&staged=1"
        )
        staged_unborn = staged_unborn_res.json()
        assert "+hello = 1" in staged_unborn["patch"]
        _git(ws, "commit", "-qm", "first")
        _git(ws, "mv", "new.py", "renamed.py")
        (ws / "gone.py").write_text("g = 1\n")
        _git(ws, "add", "gone.py")
        _git(ws, "commit", "-qm", "second")
        (ws / "renamed.py").write_text("hello = 2\n")
        os.unlink(ws / "gone.py")
        (ws / "u.py").write_text("u = 1\n")

        st_res = await authed.get("/api/threads/web:t1/workspace/git/status")

        st = st_res.json()
        by_path = {f["path"]: f for f in st["files"]}
        assert by_path["renamed.py"]["status"] == "M"
        assert by_path["gone.py"]["status"] == "D"
        assert by_path["u.py"]["status"] == "?"
        log_res = await authed.get("/api/threads/web:t1/workspace/git/log")
        log = log_res.json()
        assert len(log["commits"]) == 2


async def test_git_diff_binary_large_and_env_filtered(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _init_repo(ws)
    (ws / "img.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00old")
    (ws / ".env").write_text("TOKEN=dummy_old\n")
    (ws / "huge.py").write_text("x = 1\n")
    _git(ws, "add", ".")
    _git(ws, "commit", "-qm", "init")
    (ws / "img.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00new")
    (ws / ".env").write_text("TOKEN=changed_super_secret_value\n")
    (ws / "huge.py").write_text(
        "".join(f"line_{i} = '{i}'\n" for i in range(8000))
    )

    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        st_res = await authed.get("/api/threads/web:t1/workspace/git/status")
        st = st_res.json()
        assert all(f["path"] != ".env" for f in st["files"])
        assert ".env" not in st_res.text
        assert "changed_super_secret_value" not in st_res.text

        r_env = await authed.get(
            "/api/threads/web:t1/workspace/git/diff?path=.env"
        )
        assert r_env.status_code == 403

        r_bin_res = await authed.get(
            "/api/threads/web:t1/workspace/git/diff?path=img.png"
        )
        r_bin = r_bin_res.json()
        assert r_bin["binary"] is True

        r_huge_res = await authed.get(
            "/api/threads/web:t1/workspace/git/diff?path=huge.py"
        )
        r_huge = r_huge_res.json()
        assert len(r_huge["patch"].encode()) <= 64 * 1024 + 64
        assert r_huge["truncated"] is True


async def test_git_timeout_kills_orphan_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _init_repo(ws)
    (ws / "a.py").write_text("a = 1\n")
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    pidfile = tmp_path / "orphan.pid"
    fake_git = bindir / "git"
    fake_git.write_text(
        "#!/usr/bin/env python3\n"
        "import os, subprocess, sys, time\n"
        "if '--version' in sys.argv:\n"
        "    print('git version 2.47.3')\n"
        "    raise SystemExit(0)\n"
        "if 'rev-parse' in sys.argv:\n"
        "    print('true\\n' + os.getcwd() + '\\n.git\\n.git')\n"
        "    raise SystemExit(0)\n"
        "child = subprocess.Popen(['sleep', '60'])\n"
        f"open({str(pidfile)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    fake_git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ.get('PATH', '')}")

    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        t0 = time.monotonic()
        r = await authed.get(
            "/api/threads/web:t1/workspace/git/status", timeout=8.0
        )
        elapsed = time.monotonic() - t0
        assert 3.5 <= elapsed <= 6.5
        assert r.status_code == 200
        body = r.json()
        assert body["degraded"] is True
        assert body["degraded_reason"] == "git_timeout"
        assert pidfile.exists()
        orphan_pid = int(pidfile.read_text().strip())
        await assert_process_died(orphan_pid)


async def test_git_semaphore_caps_concurrency_and_loop_responsive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _init_repo(ws)
    (ws / "a.py").write_text("a = 1\n")
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    state_dir = tmp_path / "conc"
    state_dir.mkdir()
    script = bindir / "git"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import fcntl, os, sys, time\n"
        f"lock = open({str(state_dir / 'lk')!r}, 'w')\n"
        "fcntl.flock(lock, fcntl.LOCK_EX)\n"
        f"cur_f = {str(state_dir / 'cur')!r}\n"
        f"max_f = {str(state_dir / 'max')!r}\n"
        "cur = int(open(cur_f).read()) + 1 if os.path.exists(cur_f) else 1\n"
        "open(cur_f, 'w').write(str(cur))\n"
        "peak = int(open(max_f).read()) if os.path.exists(max_f) else 0\n"
        "if cur > peak:\n"
        "    open(max_f, 'w').write(str(cur))\n"
        "fcntl.flock(lock, fcntl.LOCK_UN)\n"
        "time.sleep(0.25)\n"
        "fcntl.flock(lock, fcntl.LOCK_EX)\n"
        "now = int(open(cur_f).read())\n"
        "open(cur_f, 'w').write(str(now - 1))\n"
        "fcntl.flock(lock, fcntl.LOCK_UN)\n"
        "print('# branch.oid (initial)\\0# branch.head main\\0')\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ.get('PATH', '')}")

    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))

        async def _health() -> float:
            t0 = time.monotonic()
            hr = await authed.get("/healthz")
            assert hr.status_code == 200
            return time.monotonic() - t0

        reqs = [
            authed.get("/api/threads/web:t1/workspace/git/status")
            for _ in range(8)
        ]
        resps, health_latency = await asyncio.gather(
            asyncio.gather(*reqs), _health()
        )
        assert all(r.status_code == 200 for r in resps)
        assert health_latency < 0.5
        peak = int((state_dir / "max").read_text())
        assert peak <= 2


# --------------------------------------------------------------- T-TOUCH


async def test_touched_files_from_parent_child_and_stream(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    long_rel = (
        "src/nika/deeply/nested/directory/with/a/name/"
        "longer_than_forty_eight_chars.py"
    )
    for rel in ("src/a.py", "src/b.py", long_rel, "src/streamed.py"):
        p = ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x\n")
    db_dir = tmp_path / "db"
    db_dir.mkdir()
    store = SQLiteEventStore(str(db_dir / "nika.storage.db"))
    calls: list[tuple[str, str]] = [
        ("write", json.dumps({"path": "src/a.py", "content": "x"})),
        ("edit", json.dumps({"path": str(ws / "src/b.py")})),
        ("batch_edit", json.dumps({"path": long_rel, "edits": []})),
        ("write", json.dumps({"path": "../outside.py", "content": "x"})),
        ("write", json.dumps({"path": "/etc/passwd", "content": "x"})),
        ("write", json.dumps({"path": ".env", "content": "x"})),
        ("write", json.dumps({"path": ".git/hooks/pre-commit"})),
        ("bash", json.dumps({"command": "echo hi"})),
        ("edit", "{not json"),
        ("edit", json.dumps({"path": 123})),
    ]
    for sid, subset in (("sess_main", calls[:2]), ("sess_coder", calls[2:])):
        epoch, tail, _ = await store.attach_writer(sid)
        events = [
            NewEvent(
                EventType.TOOL_CALL,
                1,
                idx + 1,
                payload={"call_id": f"c{idx}", "name": name, "arguments": args},
            )
            for idx, (name, args) in enumerate(subset)
        ]
        await store.append(sid, epoch, tail + 1, events)
    store.close()

    async with _ws_env(tmp_path, roots=(ws,), init_store=True) as (
        _,
        authed,
        ledger,
        _,
    ):
        await ledger.set_thread_workspace("web:t1", str(ws))
        await ledger.append_output_event(
            thread_key="web:t1",
            task_id="t_main",
            session_id="sess_main",
            specialist="main",
            kind="step",
            payload={
                "step": 1,
                "tools": [
                    {"index": 0, "name": "write", "args_summary": "`src/a.py`"},
                    {
                        "index": 1,
                        "name": "edit",
                        "args_summary": f"`{long_rel[:47]}…`",
                    },
                ],
            },
        )
        await ledger.append_output_event(
            thread_key="web:t1",
            task_id="t_coder",
            session_id="sess_coder",
            specialist="coder",
            kind="step",
            payload={
                "step": 1,
                "tools": [
                    {
                        "index": 0,
                        "name": "batch_edit",
                        "args_summary": "`src/…`",
                    }
                ],
            },
        )
        for chunk in ('{"path": "src/strea', 'med.py", "content": "hi"}'):
            await ledger.append_output_event(
                thread_key="web:t1",
                task_id="t_other",
                session_id="sess_stream_only",
                specialist="eval",
                kind="step",
                payload={
                    "step": 1,
                    "channel": "tool_call",
                    "index": 0,
                    "name": "write",
                    "args_delta": chunk,
                },
            )
        r = await authed.get("/api/threads/web:t1/workspace/touched")
        assert r.status_code == 200
        body = r.json()
        assert body["available"] is True
        paths = {f["path"] for f in body["files"]}
        assert paths == {
            "src/a.py",
            "src/b.py",
            long_rel,
            "src/streamed.py",
        }
        assert "/etc/passwd" not in r.text
        assert "outside.py" not in r.text
        by_path: dict[str, Any] = {f["path"]: f for f in body["files"]}
        assert "coder" in by_path[long_rel]["specialists"]


async def test_git_diff_rejects_hardlink_symlink_fifo_not_deleted(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _init_repo(ws)
    (ws / "config.txt").write_text("safe = true\n")
    (ws / "deleted.txt").write_text("bye = 1\n")
    _git(ws, "add", ".")
    _git(ws, "commit", "-qm", "init")
    outside = tmp_path / "outside.txt"
    outside.write_text("DUMMY_OUTSIDE_VALUE\n")
    os.unlink(ws / "config.txt")
    os.link(outside, ws / "config.txt")
    (ws / "link.txt").symlink_to(outside)
    os.mkfifo(ws / "fifo.txt")
    os.unlink(ws / "deleted.txt")

    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        r_hard = await authed.get(
            "/api/threads/web:t1/workspace/git/diff?path=config.txt"
        )
        assert r_hard.status_code == 403
        assert r_hard.json()["error"] == "hardlink_denied"
        assert "DUMMY_OUTSIDE_VALUE" not in r_hard.text

        r_link = await authed.get(
            "/api/threads/web:t1/workspace/git/diff?path=link.txt"
        )
        assert r_link.status_code == 403
        assert r_link.json()["error"] == "symlink_denied"
        assert "DUMMY_OUTSIDE_VALUE" not in r_link.text

        r_fifo = await authed.get(
            "/api/threads/web:t1/workspace/git/diff?path=fifo.txt"
        )
        assert r_fifo.status_code == 403
        assert r_fifo.json()["error"] == "not_regular_file"

        r_del = await authed.get(
            "/api/threads/web:t1/workspace/git/diff?path=deleted.txt"
        )
        assert r_del.status_code == 200
        assert "-bye = 1" in r_del.json()["patch"]


async def test_huge_int_params_and_malformed_event_step(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("x = 1\n")
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        huge = "9" * 5000
        for q in (
            f"path=a.py&offset={huge}",
            f"path=a.py&limit={huge}",
        ):
            r = await authed.get(f"/api/threads/web:t1/workspace/file?{q}")
            assert r.status_code == 400
        r_seq = await authed.get(
            f"/api/threads/web:t1/workspace/touched?after_seq={huge}"
        )
        assert r_seq.status_code == 400

        await ledger.append_output_event(
            thread_key="web:t1",
            task_id="t1",
            session_id="s1",
            specialist="main",
            kind="step",
            payload={
                "step": "not_an_int",
                "channel": "tool_call",
                "index": 0,
                "name": "write",
                "args_delta": '{"path": "a.py"}',
            },
        )
        await ledger.append_output_event(
            thread_key="web:t1",
            task_id="t1",
            session_id="s1",
            specialist="main",
            kind="step",
            payload={
                "step": ["bad"],
                "channel": "tool_call",
                "index": "bad",
                "name": "write",
                "args_delta": '{"path": "a.py"}',
            },
        )
        r_touch = await authed.get("/api/threads/web:t1/workspace/touched")
        assert r_touch.status_code == 200


async def test_git_status_keeps_rename_with_sensitive_orig_path(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _init_repo(ws)
    (ws / ".env").write_text("PLACEHOLDER=1\n")
    _git(ws, "add", ".env")
    _git(ws, "commit", "-qm", "init")
    _git(ws, "mv", ".env", "config.txt")

    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        r = await authed.get("/api/threads/web:t1/workspace/git/status")
        assert r.status_code == 200
        files = {f["path"]: f for f in r.json()["files"]}
        assert "config.txt" in files
        assert files["config.txt"]["status"] == "R"
        assert files["config.txt"]["orig_path"] == "[sensitive]"
        assert ".env" not in r.text


async def test_old_git_without_attr_source_blocks_local_filters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Git < 2.40 ignores GIT_ATTR_SOURCE; local filter drivers must degrade."""
    from nika.workspace import workspace_browser as wb

    async def _fake_version(
        self: wb.WorkspaceGitReader, eff: wb.EffectiveRoot
    ) -> tuple[int, int]:
        return (2, 39)

    monkeypatch.setattr(wb.WorkspaceGitReader, "_version", _fake_version)
    ws = tmp_path / "ws"
    ws.mkdir()
    _init_repo(ws)
    (ws / ".gitattributes").write_text("*.py filter=evil\n")
    (ws / "a.py").write_text("a = 1\n")
    _git(ws, "add", ".")
    _git(ws, "commit", "-qm", "init")
    (ws / "a.py").write_text("a = 2\n")
    canary = tmp_path / "old_git_filter_canary"
    with (ws / ".git" / "config").open("a") as fh:
        fh.write(f'\n[filter "evil"]\nclean = touch {canary}\n')

    # Poison git env so GIT_ATTR_SOURCE cannot save us on modern host git.
    real_env = wb._git_env

    def _legacy_env() -> dict[str, str]:
        env = real_env()
        env.pop("GIT_ATTR_SOURCE", None)
        return env

    monkeypatch.setattr(wb, "_git_env", _legacy_env)
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        r = await authed.get("/api/threads/web:t1/workspace/git/status")
        assert r.status_code == 200
        assert r.json()["degraded"] is True
        assert r.json()["degraded_reason"] == "custom_git_filter"
        assert not canary.exists()

        # Without any local filter driver, old git still works.
        _git(ws, "config", "--remove-section", "filter.evil")
        r2 = await authed.get("/api/threads/web:t1/workspace/git/status")
        assert r2.status_code == 200
        assert r2.json().get("degraded") is not True
        assert not canary.exists()


async def test_empty_git_info_attributes_degrades(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _init_repo(ws)
    (ws / "a.py").write_text("a = 1\n")
    info = ws / ".git" / "info"
    info.mkdir(exist_ok=True)
    (info / "attributes").write_text("")
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        r = await authed.get("/api/threads/web:t1/workspace/git/status")
        assert r.status_code == 200
        assert r.json()["degraded"] is True
        assert r.json()["degraded_reason"] == "custom_git_attributes"


async def test_touched_off_loop_recent_window_and_no_ledger_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nika.workspace import workspace_browser as wb

    ws = tmp_path / "ws_busy"
    ws.mkdir()
    (ws / "src").mkdir()
    (ws / "src" / "latest_edit.py").write_text("new = 1\n")
    (ws / "src" / "stream_latest.py").write_text("s = 1\n")
    (ws / "src" / "ancient.py").write_text("old = 1\n")
    lock_violations: list[bool] = []
    orig_probe = wb.probe_path
    orig_stat_many = wb._stat_paths_by_parent

    async with _ws_env(tmp_path, roots=(ws,), init_store=False) as (
        _,
        authed,
        ledger,
        _,
    ):

        def _checked_probe(eff: Any, rel: str) -> Any:
            lock_violations.append(ledger._lock.locked())
            return orig_probe(eff, rel)

        def _checked_stat_many(eff: Any, rels: Any) -> Any:
            lock_violations.append(ledger._lock.locked())
            return orig_stat_many(eff, rels)

        monkeypatch.setattr(wb, "probe_path", _checked_probe)
        monkeypatch.setattr(wb, "_stat_paths_by_parent", _checked_stat_many)
        await ledger.set_thread_workspace("web:busy", str(ws))
        db_file = Path(ledger.path)
        raw = sqlite3.connect(db_file)
        raw.execute("PRAGMA journal_mode=WAL")
        base_rows = [
            (
                "web:busy",
                "task_old",
                "sess_old",
                "main",
                "step",
                json.dumps({"step": i, "text": "x" * 512}),
                "2026-12-11T00:00:00Z",
            )
            for i in range(22000)
        ]
        raw.executemany(
            "INSERT INTO output_events(thread_key, task_id, session_id, "
            "specialist, kind, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            base_rows,
        )
        raw.commit()
        raw.close()
        await ledger.append_output_event(
            thread_key="web:busy",
            task_id="task_new",
            session_id="sess_new",
            specialist="coder",
            kind="step",
            payload={"step": 99, "tools": [{"name": "write"}]},
        )
        await ledger.append_output_event(
            thread_key="web:busy",
            task_id="task_stream",
            session_id="sess_stream",
            specialist="main",
            kind="step",
            payload={
                "channel": "tool_call",
                "step": 1,
                "index": 0,
                "name": "edit",
                "args_delta": json.dumps({"path": "src/stream_latest.py"}),
            },
        )
        SQLiteEventStore(str(db_file)).close()
        raw2 = sqlite3.connect(db_file)
        raw2.execute(
            "INSERT INTO session_events(session_id, seq, turn, step, attempt, "
            "writer_epoch, event_id, event_type, surface_op, payload_json, "
            "occurred_at, schema_version) VALUES "
            "('sess_new', 1, 99, 1, 1, 1, 'ev_latest', 'tool/call', 'append', ?, "
            "'2026-12-11T01:00:00Z', '1.1')",
            (
                json.dumps(
                    {
                        "call_id": "c_latest",
                        "name": "write",
                        "arguments": json.dumps(
                            {"path": "src/latest_edit.py", "content": "x"}
                        ),
                    }
                ),
            ),
        )
        raw2.commit()
        raw2.close()

        max_lag = 0.0
        stop_hb = asyncio.Event()

        async def _heartbeat() -> None:
            nonlocal max_lag
            prev = time.monotonic()
            while not stop_hb.is_set():
                await asyncio.sleep(0.01)
                now = time.monotonic()
                max_lag = max(max_lag, now - prev)
                prev = now

        hb = asyncio.create_task(_heartbeat())
        try:
            await asyncio.sleep(0.02)
            r = await authed.get("/api/threads/web:busy/workspace/touched")
            await asyncio.sleep(0.02)
        finally:
            stop_hb.set()
            await hb
        assert r.status_code == 200
        data = r.json()
        paths = [f["path"] for f in data["files"]]
        assert "src/latest_edit.py" in paths, paths
        assert "src/stream_latest.py" in paths, paths
        assert lock_violations and not any(lock_violations), lock_violations
        assert max_lag < 0.12, f"event-loop stall {max_lag * 1000:.1f}ms"


async def test_git_status_lists_untracked_files_inside_new_directories(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws_untracked"
    ws.mkdir()
    _init_repo(ws)
    (ws / "new_pkg" / "sub").mkdir(parents=True)
    (ws / "new_pkg" / "sub" / "x.py").write_text("x = 1\n")
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t_new", str(ws))
        r = await authed.get("/api/threads/web:t_new/workspace/git/status")
        assert r.status_code == 200
        paths = [f["path"] for f in r.json()["files"]]
        assert "new_pkg/sub/x.py" in paths, paths


@pytest.mark.parametrize(
    "name", [".envrc", "prod.tfvars", ".s3cfg", ".dockercfg"]
)
async def test_sensitive_envrc_tfvars_s3cfg_dockercfg_blocked(
    tmp_path: Path, name: str
) -> None:
    ws = tmp_path / "ws_sens"
    ws.mkdir()
    (ws / name).write_text("TOP_SECRET=1\n")
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t_s", str(ws))
        r = await authed.get(
            "/api/threads/web:t_s/workspace/file", params={"path": name}
        )
        assert r.status_code == 403, (name, r.status_code)
        tree = await authed.get("/api/threads/web:t_s/workspace/tree")
        names = [e["name"] for e in tree.json()["entries"]]
        assert name not in names


# ---------------------------------------------------------------- T-RAW

_PNG_1X1 = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc\xf8\xcf"
    b"\xc0\xf0\x1f\x00\x05\x05\x02\x00\xa4\x8d\x99\x84\x00\x00\x00\x00IEND"
    b"\xaeB`\x82"
)
_GIF_1X1 = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\x00\x00\x00!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
_WEBP_MIN = b"RIFF\x14\x00\x00\x00WEBPVP8 \x08\x00\x00\x00\x00\x00\x00\x00"
_JPEG_MIN = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


def _assert_raw_security_headers(resp: httpx.Response) -> None:
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["cache-control"] == "private, no-store"
    assert (
        resp.headers["content-security-policy"]
        == "sandbox; default-src 'none'"
    )
    assert resp.headers["referrer-policy"] == "no-referrer"


async def test_raw_requires_auth_and_validates_paths(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.png").write_bytes(_PNG_1X1)
    async with _ws_env(tmp_path, roots=(ws,)) as (anon, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        r = await anon.get("/api/threads/web:t1/workspace/raw?path=a.png")
        assert r.status_code == 401

        # P-16: traversal, encoded traversal, absolute, backslash, NUL
        bad_paths = [
            "../../etc/passwd",
            "%2e%2e%2f%2e%2e%2fetc%2fpasswd",
            "%252e%252e%252fetc/passwd",
            "..\\..\\etc\\passwd",
            "/etc/passwd",
            "a\x00.png",
            "a/./b.png",
        ]
        for raw_path in bad_paths:
            resp = await anon.get(
                "/api/threads/web:t1/workspace/raw",
                params={"path": raw_path},
            )
            assert resp.status_code == 401, raw_path
            resp = await authed.get(
                "/api/threads/web:t1/workspace/raw",
                params={"path": raw_path},
            )
            assert resp.status_code == 400, raw_path
            assert resp.json()["error"] == "invalid_path", raw_path

        # P-17: sensitive segments and suffixes
        for denied in (
            ".env",
            ".git/config",
            "secrets/k.txt",
            "sub/.env.local",
            "key.pem",
            "id_rsa",
        ):
            resp = await authed.get(
                "/api/threads/web:t1/workspace/raw",
                params={"path": denied},
            )
            assert resp.status_code == 403, denied
            assert resp.json()["error"] == "path_denied", denied


async def test_raw_blocks_symlinks_hardlinks_fifo_dirs_and_large(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "dir.png").mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(_PNG_1X1)
    os.symlink(outside, ws / "link.png")
    os.symlink(tmp_path, ws / "dir_link", target_is_directory=True)
    os.link(outside, ws / "hard.png")
    os.mkfifo(ws / "pipe.png")
    (ws / "big.png").write_bytes(_PNG_1X1[:8] + b"\x00" * (10 * 1024 * 1024))
    (ws / "mid.png").write_bytes(_PNG_1X1[:8] + b"\x00" * (3 * 1024 * 1024))
    (ws / "run.bin").write_bytes(b"\x7fELF")

    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        expected = {
            "link.png": (403, "symlink_denied"),
            "dir_link/outside.png": (403, "symlink_denied"),
            "hard.png": (403, "hardlink_denied"),
            "pipe.png": (403, "not_regular_file"),
            "dir.png": (403, "not_regular_file"),
            "missing.png": (404, "file_not_found"),
            "big.png": (413, "file_too_large"),
            "run.bin": (415, "unsupported_media_type"),
        }
        t0 = time.monotonic()
        for rel, (status, code) in expected.items():
            r = await authed.get(
                "/api/threads/web:t1/workspace/raw", params={"path": rel}
            )
            assert r.status_code == status, rel
            assert r.json()["error"] == code, rel
        mid = await authed.get(
            "/api/threads/web:t1/workspace/raw", params={"path": "mid.png"}
        )
        assert mid.status_code == 200
        assert time.monotonic() - t0 < 2.5


@pytest.mark.parametrize(
    ("name", "payload", "mime", "disp"),
    [
        ("pic.png", _PNG_1X1, "image/png", "inline"),
        ("pic.jpg", _JPEG_MIN, "image/jpeg", "inline"),
        ("pic.gif", _GIF_1X1, "image/gif", "inline"),
        ("pic.webp", _WEBP_MIN, "image/webp", "inline"),
        ("icon.svg", b'<svg xmlns="http://www.w3.org/2000/svg"/>', "image/svg+xml", "attachment"),
        ("page.html", b"<!doctype html><script>fetch('/api/status')</script>", "text/html; charset=utf-8", "attachment"),
        ("doc.md", b"# Hello", "text/markdown; charset=utf-8", "attachment"),
        ("flow.mmd", b"graph TD; A-->B", "text/plain; charset=utf-8", "attachment"),
    ],
)
async def test_raw_mime_disposition_etag_and_magic_bytes(
    tmp_path: Path,
    name: str,
    payload: bytes,
    mime: str,
    disp: str,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / name).write_bytes(payload)
    (ws / "fake.png").write_bytes(b"<html><script>alert(1)</script></html>")
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        r = await authed.get(
            "/api/threads/web:t1/workspace/raw", params={"path": name}
        )
        assert r.status_code == 200
        assert r.content == payload
        assert r.headers["content-type"] == mime
        assert r.headers["content-disposition"].startswith(
            f'{disp}; filename="'
        )
        _assert_raw_security_headers(r)
        etag = r.headers["etag"]
        st = (ws / name).stat()
        assert etag == f'"{st.st_mtime_ns:x}-{st.st_size:x}"'

        r304 = await authed.get(
            "/api/threads/web:t1/workspace/raw",
            params={"path": name},
            headers={"If-None-Match": etag},
        )
        assert r304.status_code == 304
        assert r304.content == b""
        assert r304.headers["etag"] == etag

        # P-20: spoofed raster magic bytes must be rejected with 415
        fake = await authed.get(
            "/api/threads/web:t1/workspace/raw?path=fake.png"
        )
        assert fake.status_code == 415
        assert fake.json()["error"] == "unsupported_media_type"


async def test_raw_filename_sanitized_in_content_disposition(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    weird = '报告";<script>.html'
    (ws / weird).write_text("<h1>ok</h1>", encoding="utf-8")
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, ledger, _):
        await ledger.set_thread_workspace("web:t1", str(ws))
        r = await authed.get(
            "/api/threads/web:t1/workspace/raw", params={"path": weird}
        )
        assert r.status_code == 200
        cd = r.headers["content-disposition"]
        assert cd.startswith("attachment; filename=\"")
        assert all(32 <= ord(c) < 127 for c in cd)
        assert '"' not in cd.split('filename="', 1)[1][:-1]
        assert "<" not in cd


async def test_attachment_download_has_nosniff_and_sandbox_csp(
    tmp_path: Path,
) -> None:
    from nika.core.attachments import AttachmentStore
    from nika.web.http_app import NikaHttpServer

    store = AttachmentStore(tmp_path / "atts")
    ref = store.save_bytes(
        "web:t1", "evil.svg", "image/svg+xml", b"<svg onload=alert(1)>"
    )
    auth = SingleUserAuth.from_file(
        write_auth_hash(tmp_path / "auth.json", "pass-123")
    )
    srv = NikaHttpServer(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(scheduler=None, allowlist=frozenset()),  # type: ignore[arg-type]
            auth=auth,
            attachments=store,
        )
    )
    app = create_http_app(srv._deps)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test.local"
    ) as client:
        login = await client.post("/auth/login", json={"password": "pass-123"})
        assert login.status_code == 200
        r = await client.get(f"/api/attachments/{ref.attachment_id}")
        assert r.status_code == 200
        assert r.headers["x-content-type-options"] == "nosniff"
        assert (
            r.headers["content-security-policy"]
            == "sandbox; default-src 'none'"
        )
        assert r.headers["content-disposition"].startswith("attachment")


# ------------------------------------------------- SEARCH & BIND


async def test_search_workspaces_matches_and_skips_hidden_deps(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    (ws / "alpha-app" / "node_modules" / "alpha-dep").mkdir(parents=True)
    (ws / "alpha-app" / ".git").mkdir()
    (ws / "alpha-app" / "pyproject.toml").write_text("[project]\n")
    (ws / "beta-service").mkdir()
    (ws / "beta-service" / "package.json").write_text("{}\n")
    (ws / "notes").mkdir()
    (ws / "groups" / "team" / "alpha-lib").mkdir(parents=True)
    (ws / ".hidden" / "alpha-secret").mkdir(parents=True)
    (ws / ".ssh").mkdir()
    (ws / ".venv" / "alpha-venv").mkdir(parents=True)
    outside = tmp_path / "outside_alpha"
    outside.mkdir()
    (ws / "alpha-link").symlink_to(outside, target_is_directory=True)

    async with _ws_env(tmp_path, roots=(ws,)) as (anon, authed, _, _):
        assert (
            await anon.get("/api/workspaces/search?q=alpha")
        ).status_code == 401

        r = await authed.get("/api/workspaces/search?q=ALPHA")
        assert r.status_code == 200
        data = r.json()
        paths = [it["path"] for it in data["results"]]
        assert paths[0] == "alpha-app"
        assert "groups/team/alpha-lib" in paths
        assert all(
            "node_modules" not in p
            and ".hidden" not in p
            and ".git" not in p
            and ".venv" not in p
            and ".ssh" not in p
            and "alpha-link" not in p
            for p in paths
        )
        first = data["results"][0]
        assert first == {
            "path": "alpha-app",
            "name": "alpha-app",
            "is_project": True,
        }

        r0 = await authed.get("/api/workspaces/search")
        assert r0.status_code == 200
        top = {it["path"]: it["is_project"] for it in r0.json()["results"]}
        assert top["alpha-app"] is True
        assert top["beta-service"] is True
        assert top["notes"] is False
        assert "groups" in top


async def test_search_workspaces_respects_scan_and_result_limits(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    for i in range(40):
        (ws / f"proj-{i:02d}").mkdir()
    async with _ws_env(tmp_path, roots=(ws,)) as (_, authed, _, _):
        r = await authed.get("/api/workspaces/search?q=proj")
        assert r.status_code == 200
        data = r.json()
        assert len(data["results"]) == 30
        assert data["truncated"] is True


async def test_put_workspace_bind_clear_and_reject_escape(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    (ws / "alpha-app").mkdir(parents=True)
    _init_repo(ws / "alpha-app")
    (ws / "beta-service").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (ws / "evil-link").symlink_to(outside, target_is_directory=True)

    async with _ws_env(tmp_path, roots=(ws,)) as (anon, authed, ledger, _):
        url = "/api/threads/web:bind/workspace"
        assert (
            await anon.put(url, json={"workspace": "alpha-app"})
        ).status_code == 401

        r = await authed.put(url, json={"workspace": "alpha-app"})
        assert r.status_code == 200
        meta = r.json()
        assert meta["available"] is True
        assert meta["workspace"] == "alpha-app"
        assert meta["followed"] is False
        assert meta["git"]["is_repo"] is True
        th = await ledger.get_thread("web:bind")
        assert th is not None
        assert th.workspace == "alpha-app"
        assert th.source == "web"

        r_abs = await authed.put(
            url, json={"workspace": str(ws / "beta-service")}
        )
        assert r_abs.status_code == 200
        assert r_abs.json()["workspace"] == "beta-service"
        th = await ledger.get_thread("web:bind")
        assert th is not None and th.workspace == "beta-service"

        for bad, reason in (
            ("../outside", "workspace_outside_roots"),
            (str(outside), "workspace_outside_roots"),
            ("evil-link", "workspace_missing"),
            ("missing-repo", "workspace_missing"),
        ):
            rb = await authed.put(url, json={"workspace": bad})
            assert rb.status_code == 400, bad
            assert rb.json()["reason"] == reason
        th = await ledger.get_thread("web:bind")
        assert th is not None and th.workspace == "beta-service"

        assert (
            await authed.put(url, json={"workspace": 123})
        ).status_code == 400
        assert (
            await authed.put(url, content="{bad json")
        ).status_code == 400

        rc = await authed.put(url, json={"workspace": ""})
        assert rc.status_code == 200
        cleared = rc.json()
        assert cleared["available"] is False
        assert cleared["reason"] == "workspace_not_set"
        th = await ledger.get_thread("web:bind")
        assert th is not None and not th.workspace


async def test_put_workspace_absolute_and_anchor_root_not_marked_followed(
    tmp_path: Path,
) -> None:
    anchor = tmp_path / "repos"
    repo = anchor / "demo"
    repo.mkdir(parents=True)
    (repo / "a.py").write_text("x = 1\n")
    async with _ws_env(tmp_path, roots=(anchor,)) as (_, authed, ledger, _):
        r = await authed.put(
            "/api/threads/web:abs/workspace",
            json={"workspace": str(repo)},
        )
        assert r.status_code == 200
        meta = r.json()
        assert meta["available"] is True
        assert meta["workspace"] == "demo"
        assert meta["followed"] is False

        await ledger.set_thread_workspace("web:anchor", str(anchor))
        m_anchor = (
            await authed.get("/api/threads/web:anchor/workspace")
        ).json()
        assert m_anchor["available"] is True
        assert m_anchor["followed"] is False


async def test_search_workspaces_multi_root_same_name_and_skip_dirs(
    tmp_path: Path,
) -> None:
    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    (root_a / "demo" / "node_modules").mkdir(parents=True)
    (root_a / "demo" / "dist").mkdir()
    (root_a / "demo" / "package.json").write_text("{}\n")
    (root_b / "demo").mkdir(parents=True)
    (root_b / "demo" / "pyproject.toml").write_text("[project]\n")

    async with _ws_env(
        tmp_path, roots=(root_a, root_b)
    ) as (_, authed, _, _):
        r = await authed.get("/api/workspaces/search?q=demo")
        assert r.status_code == 200
        paths = [it["path"] for it in r.json()["results"]]
        assert paths.count("demo") == 2
        assert not any("node_modules" in p or "dist" in p for p in paths)

        r_nm = await authed.get("/api/workspaces/search?q=node_modules")
        assert r_nm.json()["results"] == []
        r_dist = await authed.get("/api/workspaces/search?q=dist")
        assert r_dist.json()["results"] == []


# ------------------------------------------------- WORKTREE BROWSE & CARD DIFF


async def test_worktree_gitdir_browse_card_diff_and_anchor_clamp(
    tmp_path: Path,
) -> None:
    from types import SimpleNamespace

    from nika.workspace.worktrees import WorktreeManager

    repos = tmp_path / "repos"
    repo = repos / "demo"
    repo.mkdir(parents=True)
    _init_repo(repo)
    _git(repo, "checkout", "-qb", "main")
    (repo / "app.py").write_text("VALUE = 1\n")
    (repo / ".env").write_text("SECRET=1\n")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-qm", "init")

    home = tmp_path / "home"
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "notes").mkdir()
    (scratch / "notes" / "todo.md").write_text("# todo\n")
    (home / "secret.txt").parent.mkdir()
    (home / "secret.txt").write_text("TOP_SECRET\n")

    mgr = WorktreeManager(home, workspace_roots=(repos,))
    ledger = NikaLedger(tmp_path / "nika.storage.db")
    await ledger.set_thread_workspace("web:wt", "demo")
    info = await mgr.ensure("web:wt", await ledger.get_thread("web:wt"))
    assert info is not None
    wt_path = info.path
    (wt_path / "app.py").write_text("VALUE = 2\n")
    (wt_path / "feature.py").write_text("FEATURE = True\n")
    _git(wt_path, "add", "app.py", "feature.py")
    _git(wt_path, "commit", "-qm", "feat: card work")

    auth_file = write_auth_hash(tmp_path / "auth.json", "pass-123")
    auth = SingleUserAuth.from_file(auth_file)
    from nika.runtime.events import OutputEventBus

    bus = OutputEventBus(ledger)
    sched = SimpleNamespace(_deps=SimpleNamespace(worktrees=mgr))
    deps = HttpDaemonDeps(
        event_bus=bus,
        feishu_adapter=FeishuAdapter(
            scheduler=None,  # type: ignore[arg-type]
            allowlist=frozenset(),
        ),
        auth=auth,
        ledger=ledger,
        scheduler=sched,  # type: ignore[arg-type]
        workspace_roots=(repos,),
        worktree_root=home / "worktrees",
        scratch_root=scratch,
    )
    app = create_http_app(deps)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test.local"
    ) as client:
        r = await client.post("/auth/login", json={"password": "pass-123"})
        client.cookies.set("nika_session", r.cookies["nika_session"])
        await ledger.set_thread_workspace("web:wt", "demo")
        try:
            base = "/api/threads/web:wt/workspace"
            meta = (await client.get(base)).json()
            assert meta["worktree"]["available"] is True
            assert meta["worktree"]["path"] == str(wt_path)

            wm = (await client.get(base, params={"target": str(wt_path)})).json()
            assert wm["available"] is True
            assert wm["browse_target"] == "worktree"
            assert wm["git"]["is_repo"] is True
            assert not wm["git"].get("degraded")
            assert wm["git"]["branch"] == info.branch

            gs = (
                await client.get(
                    f"{base}/git/status", params={"target": str(wt_path)}
                )
            ).json()
            assert gs["is_repo"] is True
            assert not gs.get("degraded")

            card = (
                await client.get(
                    f"{base}/git/card", params={"target": str(wt_path)}
                )
            ).json()
            paths = {f["path"]: f["status"] for f in card["files"]}
            assert paths == {"app.py": "M", "feature.py": "A"}
            assert len(card["commits"]) == 1
            assert card["commits"][0]["subject"] == "feat: card work"

            diff = (
                await client.get(
                    f"{base}/git/diff",
                    params={
                        "target": str(wt_path),
                        "path": "feature.py",
                        "scope": "card",
                    },
                )
            ).json()
            assert "+FEATURE = True" in diff["patch"]

            fwin = (
                await client.get(
                    f"{base}/file",
                    params={"target": str(wt_path), "path": "feature.py"},
                )
            ).json()
            assert fwin["available"] is True
            assert fwin["lines"] == ["FEATURE = True"]

            # Anchor root itself, ~/.nika equivalent, traversal, and .git/.env stay blocked.
            for bad_target in (str(home), str(home / "worktrees"), str(scratch)):
                bm = (await client.get(base, params={"target": bad_target})).json()
                assert bm["available"] is False, bad_target

            # Sibling card's worktree and unregistered scratch dirs are NOT authorized.
            await ledger.set_thread_workspace("web:other", "demo")
            other_info = await mgr.ensure("web:other", await ledger.get_thread("web:other"))
            assert other_info is not None
            for foreign in (str(other_info.path), str(scratch / "notes")):
                fm = (await client.get(base, params={"target": foreign})).json()
                assert fm["available"] is False, foreign

            # Server-recorded write by this thread into scratch registers that dir.
            await bus.emit(
                thread_key="web:wt",
                task_id="t_wt",
                session_id="s_wt",
                specialist="coder",
                kind="step",
                payload={
                    "step": 1,
                    "tools": [
                        {
                            "name": "write",
                            "done": True,
                            "ws": {"op": "write", "path": str(scratch / "notes" / "todo.md")},
                        }
                    ],
                },
            )
            sm = (
                await client.get(
                    f"{base}/tree", params={"target": str(scratch / "notes")}
                )
            ).json()
            assert sm["available"] is True
            assert [e["name"] for e in sm["entries"]] == ["todo.md"]
            other_sm = (
                await client.get(
                    "/api/threads/web:other/workspace",
                    params={"target": str(scratch / "notes")},
                )
            ).json()
            assert other_sm["available"] is False

            for bad_rel in (".git", ".env", "../secret.txt"):
                resp = await client.get(
                    f"{base}/file",
                    params={"target": str(wt_path), "path": bad_rel},
                )
                assert resp.status_code in (400, 403, 404), bad_rel
                assert "TOP_SECRET" not in resp.text
                assert "SECRET=1" not in resp.text

            # Fake .git pointer inside a normal workspace root still degrades.
            fake = repos / "fake_wt"
            fake.mkdir()
            (fake / ".git").write_text(f"gitdir: {tmp_path / 'outside_git'}\n")
            fm = (await client.get(base, params={"target": str(fake)})).json()
            assert fm["browse_target"] == "workspace"
            assert fm["git"].get("degraded") is True
        finally:
            await ledger.close()


async def test_raw_authorizes_thread_touched_scratch_dir_and_reports_workspace_reason(
    tmp_path: Path,
) -> None:
    repos = tmp_path / "repos"
    repos.mkdir()
    nika_home = tmp_path / ".nika"
    scratch = nika_home / "scratch"
    card_a = scratch / "card-a"
    card_b = scratch / "card-b"
    card_stream = scratch / "card-stream"
    for d in (card_a, card_b, card_stream):
        d.mkdir(parents=True)
    (card_a / "report.html").write_text("<!doctype html><h1>ok</h1>", encoding="utf-8")
    (card_b / "other.html").write_text("<h1>private</h1>", encoding="utf-8")
    (card_stream / "streamed.html").write_text("<h1>streamed</h1>", encoding="utf-8")
    (scratch / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (nika_home / "secrets.env").write_text("TOKEN=secret\n", encoding="utf-8")

    auth = SingleUserAuth.from_file(write_auth_hash(tmp_path / "auth.json", "pw"))
    ledger = NikaLedger(tmp_path / "db" / "nika.storage.db")
    # Persisted step event only (no in-memory OutputEventBus emit), mimicking
    # a daemon restart after the agent wrote the HTML report.
    await ledger.append_output_event(
        thread_key="web:main-card",
        task_id="task_a",
        session_id="sess_a",
        specialist="coder",
        kind="step",
        payload={
            "step": 1,
            "tools": [
                {
                    "name": "write",
                    "done": True,
                    "args": {"path": str(card_a / "report.html")},
                }
            ],
        },
    )
    await ledger.append_output_event(
        thread_key="web:stream-card",
        task_id="task_s",
        session_id="sess_s",
        specialist="coder",
        kind="step",
        payload={
            "step": 1,
            "channel": "tool_call",
            "args_delta": json.dumps({"path": str(card_stream / "streamed.html")}),
        },
    )
    await ledger.set_thread_workspace("web:main-card", "main")
    await ledger.set_thread_workspace("web:stream-card", "main")
    deps = HttpDaemonDeps(
        feishu_adapter=FeishuAdapter(
            scheduler=None,  # type: ignore[arg-type]
            allowlist=frozenset(),
        ),
        auth=auth,
        ledger=ledger,
        workspace_roots=(repos,),
        scratch_root=scratch,
    )
    app = create_http_app(deps)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test.local"
        ) as client:
            r = await client.post("/auth/login", json={"password": "pw"})
            assert r.status_code == 200

            ok = await client.get(
                "/api/threads/web:main-card/workspace/raw",
                params={"path": "report.html", "target": str(card_a)},
            )
            assert ok.status_code == 200, ok.text
            assert "<h1>ok</h1>" in ok.text

            streamed = await client.get(
                "/api/threads/web:stream-card/workspace/raw",
                params={"path": "streamed.html", "target": str(card_stream)},
            )
            assert streamed.status_code == 200, streamed.text

            # Untouched sibling scratch dirs (even another thread's), scratch_root,
            # and ~/.nika itself remain unauthorized.
            for tk, bad_target, rel in (
                ("web:main-card", str(card_b), "other.html"),
                ("web:main-card", str(card_stream), "streamed.html"),
                ("web:main-card", str(scratch), "report.html"),
                ("web:main-card", str(nika_home), "report.html"),
            ):
                resp = await client.get(
                    f"/api/threads/{tk}/workspace/raw",
                    params={"path": rel, "target": bad_target},
                )
                assert resp.status_code == 404, (bad_target, resp.text)
                body = resp.json()
                assert body["reason"] == "workspace_outside_roots", body

            # Sensitive filenames are rejected outright even under scratch.
            for bad_rel, tgt in (
                ("../.env", str(card_a)),
                ("secrets.env", str(nika_home)),
            ):
                denied = await client.get(
                    "/api/threads/web:main-card/workspace/raw",
                    params={"path": bad_rel, "target": tgt},
                )
                assert denied.status_code in (400, 403), (bad_rel, denied.text)

            # Without target, workspace='main' is outside workspace_roots:
            # reason must be workspace_missing, not file_not_found.
            missing_ws = await client.get(
                "/api/threads/web:main-card/workspace/raw",
                params={"path": "report.html"},
            )
            assert missing_ws.status_code == 404
            body = missing_ws.json()
            assert body["reason"] == "workspace_missing", body
            assert body["error"] == "file_not_found", body
    finally:
        await ledger.close()


async def test_scratch_symlink_alias_authorized_and_escape_rejected(
    tmp_path: Path,
) -> None:
    import sqlite3

    from nika.workspace.workspace_browser import (
        authorized_scratch_dirs,
        collect_thread_scratch_paths,
    )

    real_home = tmp_path / "real_home"
    real_scratch = real_home / "scratch"
    card_sym = real_scratch / "card-sym"
    card_other = real_scratch / "card-other"
    card_sym.mkdir(parents=True)
    card_other.mkdir(parents=True)
    (card_sym / "report.html").write_text("<h1>alias-ok</h1>", encoding="utf-8")
    (card_other / "other.html").write_text("<h1>other</h1>", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.html").write_text("<h1>secret</h1>", encoding="utf-8")
    # Mimic macOS /var -> /private/var: tools record the alias path while
    # scratch_root resolves to the real directory.
    alias = tmp_path / "var_alias"
    alias.symlink_to(real_home, target_is_directory=True)
    (card_sym / "escape").symlink_to(outside, target_is_directory=True)

    alias_report = str(alias / "scratch" / "card-sym" / "report.html")
    traversal_hint = str(alias / "scratch" / "card-sym" / ".." / "card-other" / "other.html")
    escape_hint = str(card_sym / "escape" / "secret.html")

    assert authorized_scratch_dirs(real_scratch, [alias_report]) == [
        card_sym.resolve(),
        (card_sym / "report.html").resolve(),
    ]
    assert authorized_scratch_dirs(real_scratch, [traversal_hint]) == []
    assert authorized_scratch_dirs(real_scratch, [escape_hint]) == []

    auth = SingleUserAuth.from_file(write_auth_hash(tmp_path / "auth.json", "pw"))
    ledger = NikaLedger(tmp_path / "db" / "nika.storage.db")
    for idx, hint in enumerate((alias_report, traversal_hint, escape_hint)):
        await ledger.append_output_event(
            thread_key="web:sym-card",
            task_id=f"task_{idx}",
            session_id="sess_sym",
            specialist="coder",
            kind="step",
            payload={
                "step": idx + 1,
                "tools": [{"name": "write", "done": True, "args": {"path": hint}}],
            },
        )
    conn = sqlite3.connect(ledger.path)
    conn.row_factory = sqlite3.Row
    try:
        hints = collect_thread_scratch_paths(
            conn, thread_key="web:sym-card", scratch_root=real_scratch
        )
    finally:
        conn.close()
    assert hints == [str((card_sym / "report.html").resolve())]

    await ledger.set_thread_workspace("web:sym-card", "main")
    deps = HttpDaemonDeps(
        feishu_adapter=FeishuAdapter(
            scheduler=None,  # type: ignore[arg-type]
            allowlist=frozenset(),
        ),
        auth=auth,
        ledger=ledger,
        workspace_roots=(tmp_path / "repos",),
        scratch_root=real_scratch,
    )
    app = create_http_app(deps)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test.local"
        ) as client:
            r = await client.post("/auth/login", json={"password": "pw"})
            assert r.status_code == 200
            for target in (str(alias / "scratch" / "card-sym"), str(card_sym)):
                ok = await client.get(
                    "/api/threads/web:sym-card/workspace/raw",
                    params={"path": "report.html", "target": target},
                )
                assert ok.status_code == 200, (target, ok.text)
                assert "alias-ok" in ok.text

            untouched = await client.get(
                "/api/threads/web:sym-card/workspace/raw",
                params={"path": "other.html", "target": str(card_other)},
            )
            assert untouched.status_code == 404
            assert untouched.json()["reason"] == "workspace_outside_roots"

            escaped = await client.get(
                "/api/threads/web:sym-card/workspace/raw",
                params={"path": "escape/secret.html", "target": str(card_sym)},
            )
            assert escaped.status_code == 403, escaped.text
            assert "secret" not in escaped.text
    finally:
        await ledger.close()


def test_browse_target_authorization_policy_scoped_to_own_card(
    tmp_path: Path,
) -> None:
    from nika.workspace.workspace_browser import (
        WorkspaceUnavailable,
        resolve_thread_browse_target,
    )

    repos = tmp_path / "repos"
    (repos / "demo").mkdir(parents=True)
    home = tmp_path / "home"
    wt_root = home / "worktrees"
    wt_a = wt_root / "demo-aaaa1111"
    wt_b = wt_root / "demo-bbbb2222"
    wt_a.mkdir(parents=True)
    wt_b.mkdir(parents=True)
    sc_root = home / "scratch"
    (sc_root / "card-a" / "sub").mkdir(parents=True)
    (sc_root / "other-card").mkdir(parents=True)
    (home / "nika.storage.db").write_text("db", encoding="utf-8")

    def allowed(target: Path, **kw: object) -> bool:
        eff = resolve_thread_browse_target(
            str(target),
            workspace_roots=(repos,),
            card_worktree=wt_a,
            worktree_root=wt_root,
            scratch_root=sc_root,
            **kw,  # type: ignore[arg-type]
        )
        return not isinstance(eff, WorkspaceUnavailable)

    with_own_scratch = {
        "thread_scratch_paths": [str(sc_root / "card-a" / "sub" / "note.md")]
    }
    assert allowed(repos / "demo") is True
    assert allowed(wt_a) is True
    assert allowed(wt_b) is False
    assert allowed(wt_root) is False
    assert allowed(home) is False
    assert allowed(sc_root) is False
    assert allowed(sc_root / "other-card") is False
    assert allowed(sc_root / "card-a") is False
    assert allowed(sc_root / "card-a", **with_own_scratch) is True
    assert allowed(sc_root / "card-a" / "sub", **with_own_scratch) is True
    assert allowed(sc_root / "other-card", **with_own_scratch) is False
    # A worktree path name that merely looks like this card's repo is not enough.
    assert allowed(wt_b, thread_scratch_paths=[str(wt_b / "x.py")]) is False


async def test_card_changes_covers_all_states_and_excludes_reverts(
    tmp_path: Path,
) -> None:
    import asyncio

    from nika.workspace.workspace_browser import (
        WorkspaceGitReader,
        WorkspaceUnavailable,
        resolve_effective_root,
    )

    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    _git(repo, "checkout", "-qb", "main")
    (repo / "committed.py").write_text("A = 1\n")
    (repo / "unstaged.py").write_text("B = 1\n")
    (repo / "reverted.py").write_text("KEEP = 1\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")

    wt = tmp_path / "wt"
    _git(repo, "worktree", "add", "-qb", "card/feat", str(wt), "main")

    (wt / "committed.py").write_text("A = 2\n")
    (wt / "reverted.py").write_text("TEMP = 2\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-qm", "card commit")
    # Revert reverted.py back to base content in the working tree -> no net change.
    _git(wt, "checkout", "main", "--", "reverted.py")
    _git(wt, "reset", "-q", "HEAD", "--", "reverted.py")

    (wt / "staged.py").write_text("S = 1\n")
    _git(wt, "add", "staged.py")
    (wt / "unstaged.py").write_text("B = 2\n")
    (wt / "untracked.md").write_text("# notes\n")

    eff = resolve_effective_root((tmp_path,), str(wt))
    assert not isinstance(eff, WorkspaceUnavailable)
    reader = WorkspaceGitReader(asyncio.Semaphore(2))
    out = await reader.card_changes(eff)
    by_path = {f["path"]: f for f in out["files"]}
    assert set(by_path) == {"committed.py", "staged.py", "unstaged.py", "untracked.md"}
    assert by_path["committed.py"]["committed"] is True
    assert by_path["committed.py"]["staged"] is False
    assert by_path["staged.py"]["staged"] is True
    assert by_path["staged.py"]["committed"] is False
    assert by_path["unstaged.py"]["unstaged"] is True
    assert by_path["untracked.md"]["untracked"] is True
    assert by_path["untracked.md"]["status"] == "A"
    assert len(out["commits"]) == 1
