"""Workspace file mention index: security, bounded scan, cache, and routing."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import CandidateRequest, FinishReason, ModelResponse
from support import build_ledger_store, make_minimal_packs

from nika import workspace as ws_mod
from nika.auth import SingleUserAuth
from nika.contracts import SpecialistId
from nika.db import NikaLedger
from nika.delivery import SchedulerDeps
from nika.events import OutputEventBus
from nika.feishu import FeishuAdapter, RecordedFeishuTransport
from nika.http_app import HttpDaemonDeps, create_http_app
from nika.scheduler import NikaScheduler
from nika.tools import NikaToolRuntime
from nika.workspace import WorkspaceFileIndex, resolve_read_path


class _CaptureProvider:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def complete(
        self,
        request: CandidateRequest,
        *,
        attempt: int,
        cancel: asyncio.Event,
    ) -> ModelResponse:
        del attempt, cancel
        sys_prompt = str(request.messages[0].content or "")
        user_text = str(request.messages[-1].content or "")
        self.calls.append((sys_prompt, user_text))
        return ModelResponse(
            content="ACK",
            finish_reason=FinishReason.STOP,
        )


def _build_app(
    tmp_path: Path,
    *,
    roots: tuple[Path, ...] = (),
    scheduler: Any | None = None,
    ledger: NikaLedger | None = None,
) -> tuple[Any, OutputEventBus]:
    bus = OutputEventBus(ledger) if ledger is not None else None
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=scheduler,
                allowlist=frozenset(),
            ),
            auth=SingleUserAuth.from_plaintext("pw"),
            scheduler=scheduler,
            ledger=ledger,
            event_bus=bus,
            workspace_roots=roots,
        )
    )
    return app, bus  # type: ignore[return-value]


@asynccontextmanager
async def _authed_client(app: Any) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test"
    ) as client:
        login = await client.post("/auth/login", json={"password": "pw"})
        client.cookies.set("nika_session", login.cookies["nika_session"])
        yield client


async def test_workspace_files_requires_auth_without_scanning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scans = 0
    real_scandir = os.scandir

    def counting_scandir(path: Any = ".") -> Any:
        nonlocal scans
        scans += 1
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", counting_scandir)
    app, _ = _build_app(tmp_path, roots=(tmp_path,))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test"
    ) as client:
        res = await client.get("/api/workspace/files")
    assert res.status_code == 401
    assert scans == 0


async def test_empty_roots_never_expose_host_dirs(tmp_path: Path) -> None:
    app, _ = _build_app(tmp_path, roots=())
    async with _authed_client(app) as client:
        for target in ("", "/etc", "/root/.nika", "~/.nika"):
            res = await client.get(
                "/api/workspace/files", params={"workspace": target}
            )
            assert res.status_code == 200
            data = res.json()
            assert data["workspace_found"] is False
            assert data["files"] == []


async def test_workspace_param_validation_and_containment(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "ok.py").write_text("x = 1\n", encoding="utf-8")
    app, _ = _build_app(tmp_path, roots=(root,))
    async with _authed_client(app) as client:
        for bad in ("../../etc", "a/../../etc", "bad\x00ws", "x" * 257):
            res = await client.get(
                "/api/workspace/files", params={"workspace": bad}
            )
            assert res.status_code == 400, bad
            assert res.json()["error"] == "invalid_workspace"
        for outside in ("/etc", "/root/.nika", "~/.nika", "missing-repo"):
            res = await client.get(
                "/api/workspace/files", params={"workspace": outside}
            )
            assert res.status_code == 200
            assert res.json()["workspace_found"] is False
            assert res.json()["files"] == []
        for tricky_q in ("../", "../../secrets", "\x00"):
            res = await client.get(
                "/api/workspace/files", params={"q": tricky_q}
            )
            assert res.status_code == 200
            assert res.json()["files"] == []


async def test_symlinks_deep_tree_pruning_and_sensitive_filtering(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ws"
    repo = root / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "app.py").write_text("print(1)\n", encoding="utf-8")
    (repo / "中文 文档.md").write_text("# doc\n", encoding="utf-8")
    (repo / "bad\nname.py").write_text("x\n", encoding="utf-8")
    (repo / "tab\tname.py").write_text("x\n", encoding="utf-8")
    for d in (
        ".git", "node_modules", ".venv", "__pycache__", ".cache",
        ".ssh", ".aws", ".gnupg", ".nika", "dist", "build", "target",
    ):
        (repo / d).mkdir()
        (repo / d / "secret_inside.txt").write_text("no\n", encoding="utf-8")
    for f in (
        ".env", ".env.local", "secrets.env", "cert.pem",
        "server.key", "id_rsa", "id_rsa.pub",
    ):
        (repo / f).write_text("secret\n", encoding="utf-8")
    (repo / "link_passwd").symlink_to("/etc/passwd")
    (repo / "link_etc").symlink_to("/etc")
    (repo / "loop").symlink_to(repo)

    # 1050-level deep directory must not blow the Python stack
    deep = repo / "deep"
    deep.mkdir()
    fd = os.open(deep, os.O_RDONLY)
    try:
        for _ in range(1049):
            os.mkdir("a", dir_fd=fd)
            nxt = os.open("a", os.O_RDONLY, dir_fd=fd)
            os.close(fd)
            fd = nxt
        leaf = os.open(
            "leaf.txt", os.O_WRONLY | os.O_CREAT, 0o644, dir_fd=fd
        )
        os.write(leaf, b"leaf\n")
        os.close(leaf)
    finally:
        os.close(fd)

    app, _ = _build_app(tmp_path, roots=(root,))
    async with _authed_client(app) as client:
        res = await client.get(
            "/api/workspace/files",
            params={"workspace": "repo", "limit": "999999"},
        )
        assert res.status_code == 200
        assert res.headers["cache-control"] == "private, no-store"
        data = res.json()
        assert data["workspace_found"] is True
        assert len(data["files"]) <= 50
        refs = [f["ref"] for f in data["files"]]
        assert "repo/src/app.py" in refs
        assert "repo/中文 文档.md" in refs
        for ref in refs:
            assert not ref.startswith("/") and ".." not in ref
            assert "secret" not in ref and "link_" not in ref
            assert ".env" not in ref and ".pem" not in ref
            assert "id_rsa" not in ref and "\n" not in ref and "\t" not in ref
            assert resolve_read_path(ref, (root,)).is_file()
        # Fuzzy basename query ranks app.py first
        hit = await client.get(
            "/api/workspace/files",
            params={"workspace": "repo", "q": "app", "limit": "1"},
        )
        assert hit.json()["files"][0]["ref"] == "repo/src/app.py"
        assert hit.json()["files"][0]["path"] == "src/app.py"
    # Iterative fd-based teardown avoids shutil.rmtree recursion limits
    stack: list[tuple[int, int | None, str]] = [
        (os.open(repo, os.O_RDONLY), None, "")
    ]
    try:
        while stack:
            cur_fd, parent_fd, name = stack[-1]
            subdirs: list[tuple[int, int, str]] = []
            for child in os.listdir(cur_fd):
                st = os.stat(child, dir_fd=cur_fd, follow_symlinks=False)
                if os.path.stat.S_ISDIR(st.st_mode):
                    child_fd = os.open(child, os.O_RDONLY, dir_fd=cur_fd)
                    subdirs.append((child_fd, cur_fd, child))
                else:
                    os.unlink(child, dir_fd=cur_fd)
            if subdirs:
                stack.extend(reversed(subdirs))
                continue
            stack.pop()
            os.close(cur_fd)
            if parent_fd is not None:
                os.rmdir(name, dir_fd=parent_fd)
    finally:
        for open_fd, _, _ in stack:
            os.close(open_fd)


async def test_cache_ttl_singleflight_budget_and_event_loop_lag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "big"
    root.mkdir()
    for i in range(110):
        sub = root / f"pkg_{i:03d}"
        sub.mkdir()
        for j in range(200):
            (sub / f"mod_{j:03d}.py").write_text("x = 1\n", encoding="utf-8")
    app, _ = _build_app(tmp_path, roots=(root,))

    scans = 0
    real_scandir = os.scandir

    def counting_scandir(path: Any = ".") -> Any:
        nonlocal scans
        scans += 1
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", counting_scandir)
    async with _authed_client(app) as client:
        lags: list[float] = []
        stop = asyncio.Event()

        async def heartbeat() -> None:
            prev = time.monotonic()
            while not stop.is_set():
                await asyncio.sleep(0.005)
                now = time.monotonic()
                lags.append(now - prev)
                prev = now

        hb = asyncio.create_task(heartbeat())
        try:
            t0 = time.monotonic()
            responses = await asyncio.gather(
                *[
                    client.get(
                        "/api/workspace/files",
                        params={"q": f"mod_{k:03d}", "limit": "10"},
                    )
                    for k in range(10)
                ]
            )
            cold_elapsed = time.monotonic() - t0
        finally:
            stop.set()
            await hb
        assert all(r.status_code == 200 for r in responses)
        assert responses[0].json()["truncated"] is True
        assert cold_elapsed < 0.6
        assert scans <= 400, scans
        max_lag = max(lags) if lags else 0.0
        assert max_lag < 0.05, f"event loop stalled {max_lag:.3f}s"

        # Warm cache: zero extra scandir calls across distinct queries
        before = scans
        t1 = time.monotonic()
        for k in range(10):
            warm = await client.get(
                "/api/workspace/files", params={"q": f"pkg_{k:03d}"}
            )
            assert warm.status_code == 200
        assert time.monotonic() - t1 < 0.15
        assert scans == before

        # Oversized query/limit clamp safely
        clamped = await client.get(
            "/api/workspace/files", params={"q": "m" * 5000, "limit": "99999"}
        )
        assert clamped.status_code == 200
        assert len(clamped.json()["files"]) <= 50


def test_index_ttl_expiry_and_single_scan(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("1\n", encoding="utf-8")
    now = [100.0]
    index = WorkspaceFileIndex(ttl=5.0, clock=lambda: now[0])
    first = index.search("", (tmp_path,), "a", 10)
    (tmp_path / "b.py").write_text("2\n", encoding="utf-8")
    cached = index.search("", (tmp_path,), "b", 10)
    assert first["files"][0]["ref"] == "a.py"
    assert cached["files"] == []
    now[0] += 6.0
    refreshed = index.search("", (tmp_path,), "b", 10)
    assert refreshed["files"][0]["ref"] == "b.py"
    assert isinstance(index, ws_mod.WorkspaceFileIndex)


async def test_specialist_mention_routes_thread_and_preserves_prompt(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "nika.db")
    provider = _CaptureProvider()
    deps = SchedulerDeps(
        ledger=storage.ledger,
        store=storage.store,
        provider=provider,  # type: ignore[arg-type]
        runtime=NikaToolRuntime(),
        packs=make_minimal_packs(SpecialistId.MAIN, SpecialistId.CODER),
        feishu_transport=RecordedFeishuTransport(),
        event_bus=OutputEventBus(storage.ledger),
        workspace_roots=(tmp_path,),
    )
    sched = NikaScheduler(deps)
    try:
        app, _ = _build_app(
            tmp_path, scheduler=sched, ledger=storage.ledger
        )
        async with _authed_client(app) as client:
            files_res = await client.get("/api/workspace/files")
            assert files_res.status_code == 200  # roots read from scheduler
            prompt = "@coder 看下 @[file:app.py] 与 @[file:../../etc/passwd]"
            r1 = await client.post(
                "/api/threads/web:route1/messages",
                json={"text": prompt, "specialist": "coder"},
            )
            assert r1.status_code == 200, r1.text
            for _ in range(100):
                if provider.calls:
                    break
                await asyncio.sleep(0.02)
            thread = await storage.ledger.get_thread("web:route1")
            assert thread is not None
            assert thread.focus_specialist == "coder"
            tasks = await storage.ledger.list_tasks_for_thread("web:route1")
            assert tasks[0].specialist == "coder"
            assert tasks[0].prompt == prompt
            assert provider.calls[0][0] == "coder"
            assert "/etc/passwd" not in provider.calls[0][1].replace(
                "@[file:../../etc/passwd]", ""
            )

            r2 = await client.post(
                "/api/threads/web:route1/messages",
                json={"text": "@main 继续", "specialist": "main"},
            )
            assert r2.status_code == 200
            for _ in range(100):
                if len(provider.calls) >= 2:
                    break
                await asyncio.sleep(0.02)
            thread2 = await storage.ledger.get_thread("web:route1")
            assert thread2 is not None
            assert thread2.focus_specialist == "main"
            assert provider.calls[1][0] == "main"
    finally:
        await sched.close()
        await storage.close()


async def test_ten_thousand_files_and_truncated_fallback_are_searchable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "big"
    big = root / "repo"
    big.mkdir(parents=True)
    for d in range(100):
        sub = big / f"d{d:03d}"
        sub.mkdir()
        for f in range(100):
            (sub / f"file_{f:04d}.py").write_text("x = 1\n", encoding="utf-8")
    app, _ = _build_app(tmp_path, roots=(root,))
    async with _authed_client(app) as client:
        t0 = time.monotonic()
        r1 = await client.get(
            "/api/workspace/files",
            params={"workspace": "repo", "q": "file_0050", "limit": "50"},
        )
        assert time.monotonic() - t0 < 0.4
        files1 = r1.json()["files"]
        assert len(files1) == 50
        assert all(f["name"] == "file_0050.py" for f in files1)

        # Force a truncated snapshot to exercise the targeted fallback scan
        monkeypatch.setattr(ws_mod, "_INDEX_MAX_FILES", 300)
        monkeypatch.setattr(ws_mod, "_INDEX_MAX_VISITED", 800)
        app2, _ = _build_app(tmp_path, roots=(root,))
        async with _authed_client(app2) as c2:
            r2 = await c2.get(
                "/api/workspace/files",
                params={
                    "workspace": "repo",
                    "q": "d099/file_0099",
                    "limit": "10",
                },
            )
            refs2 = [f["ref"] for f in r2.json()["files"]]
            assert "repo/d099/file_0099.py" in refs2, refs2
            r3 = await c2.get(
                "/api/workspace/files",
                params={"workspace": "repo", "q": "file_0099", "limit": "50"},
            )
            assert len(r3.json()["files"]) >= 10


async def test_truncated_fallback_never_leaks_pruned_dirs_or_pollutes_cache(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "huge"
    ws.mkdir()
    for i in range(105):
        sub = ws / f"d{i:03d}"
        sub.mkdir()
        for j in range(200):
            (sub / f"file_{j:03d}.py").write_text("x\n", encoding="utf-8")
    for rel in (
        ".aws/credentials",
        ".AWS/credentials",
        ".git/config",
        ".GIT/config",
        ".ssh/config",
        ".nika/config.toml",
        "node_modules/pkg/index.js",
    ):
        target = ws / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("secret\n", encoding="utf-8")
    gh = ws / ".github" / "workflows"
    gh.mkdir(parents=True)
    (gh / "ci.yml").write_text("name: ci\n", encoding="utf-8")
    (ws / "alias_aws").symlink_to(ws / ".aws")

    index = WorkspaceFileIndex()
    first = index.search("", (ws,), "", 20)
    assert first["truncated"] is True
    assert first["files"]

    for q in (
        ".aws/credentials",
        ".AWS/credentials",
        ".git/config",
        ".GIT/config",
        ".ssh/config",
        ".nika/config.toml",
        "node_modules/pkg/index.js",
        "alias_aws/credentials",
    ):
        hit = index.search("", (ws,), q, 20)
        assert hit["files"] == [], (q, hit["files"])

    # Shared snapshot cache must remain unpolluted and still marked truncated
    for bare in ("credentials", "config", "config.toml", "index.js"):
        hit = index.search("", (ws,), bare, 50)
        refs = [f["ref"] for f in hit["files"]]
        assert not any(
            r.startswith((".aws/", ".git/", ".ssh/", ".nika/", "node_modules/"))
            for r in refs
        ), (bare, refs)

    # Non-pruned dot directories like .github still work via subdir fallback
    ok = index.search("", (ws,), ".github/workflows/ci.yml", 10)
    assert [f["ref"] for f in ok["files"]] == [".github/workflows/ci.yml"]
    after = index.search("", (ws,), "", 20)
    assert after["truncated"] is True


def test_truncated_fallback_negative_result_is_cached_briefly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "huge_neg"
    ws.mkdir()
    for i in range(105):
        sub = ws / f"d{i:03d}"
        sub.mkdir()
        for j in range(200):
            (sub / f"file_{j:03d}.py").write_text("x\n", encoding="utf-8")
    scans = 0
    real_scan = ws_mod._scan_workspace_files

    def counting_scan(*args: Any, **kwargs: Any) -> Any:
        nonlocal scans
        scans += 1
        return real_scan(*args, **kwargs)

    monkeypatch.setattr(ws_mod, "_scan_workspace_files", counting_scan)
    now = [1000.0]
    index = WorkspaceFileIndex(ttl=5.0, clock=lambda: now[0])
    index.search("", (ws,), "", 10)
    assert scans == 1
    t0 = time.monotonic()
    r1 = index.search("", (ws,), "no_such_file_xyz", 10)
    cold = time.monotonic() - t0
    assert scans == 2 and r1["files"] == []
    t1 = time.monotonic()
    index.search("", (ws,), "no_such_file_xyz", 10)
    warm = time.monotonic() - t1
    assert scans == 2, scans
    assert warm < 0.02 and warm < cold / 5
    now[0] += 4.0
    index.search("", (ws,), "no_such_file_xyz", 10)
    assert scans == 3


def test_subsequence_query_is_linear_time_under_adversarial_input(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "redos"
    sub = ws / "src" / ("a" * 80)
    sub.mkdir(parents=True)
    (sub / "foo.py").write_text("x\n", encoding="utf-8")
    (ws / "src" / "beta").mkdir(parents=True)
    (ws / "src" / "beta" / "file.py").write_text("x\n", encoding="utf-8")
    index = WorkspaceFileIndex()
    t0 = time.monotonic()
    miss = index.search("", (ws,), "a" * 30 + "z", 20)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.25, elapsed
    assert miss["files"] == []
    hit = index.search("", (ws,), "sbf", 20)
    assert [f["ref"] for f in hit["files"]] == ["src/beta/file.py"]


def test_unicode_case_expansion_filenames_do_not_crash_search(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "unicode_ws"
    (ws / "İİİ").mkdir(parents=True)
    (ws / "İİİ" / "a.py").write_text("x\n", encoding="utf-8")
    (ws / "Straße").mkdir(parents=True)
    (ws / "Straße" / "notes.md").write_text("x\n", encoding="utf-8")
    index = WorkspaceFileIndex()
    for q in ("py", "İİİ", "straße", "notes"):
        hit = index.search("", (ws,), q, 20)
        assert hit["workspace_found"] is True
    refs = {f["ref"] for f in index.search("", (ws,), "py", 20)["files"]}
    assert refs == {"İİİ/a.py"}
    md = index.search("", (ws,), "straße", 20)
    assert [f["ref"] for f in md["files"]] == ["Straße/notes.md"]
