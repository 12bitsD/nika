"""Backend contracts for session-follow live workspace panel."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from nextloop import EventType, NewEvent

from nika.contracts import TaskKind
from nika.im.feishu import FeishuAdapter
from nika.runtime.events import OutputEventBus, _format_step_tools
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import ChildTaskSpec
from nika.web.auth import SingleUserAuth, write_auth_hash
from nika.web.http_app import HttpDaemonDeps, create_http_app
from nika.workspace import workspace_browser as wb_module
from nika.workspace.workspace_browser import (
    WorkspaceActivityTracker,
    WorkspaceGitReader,
    WorkspaceUnavailable,
    collect_touched_files,
    resolve_effective_root,
    resolve_followed_root,
)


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


async def _live_client(
    tmp_path: Path, roots: tuple[Path, ...]
) -> tuple[httpx.AsyncClient, NikaLedger, OutputEventBus]:
    db_dir = tmp_path / "db_live"
    db_dir.mkdir(exist_ok=True)
    ledger = NikaLedger(db_dir / "nika.storage.db")
    bus = OutputEventBus(ledger)
    auth = SingleUserAuth.from_file(
        write_auth_hash(tmp_path / "auth_live.json", "pass-123")
    )
    deps = HttpDaemonDeps(
        feishu_adapter=FeishuAdapter(scheduler=None, allowlist=frozenset()),  # type: ignore[arg-type]
        auth=auth,
        ledger=ledger,
        workspace_roots=roots,
        event_bus=bus,
    )
    app = create_http_app(deps)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test.local"
    ) as login_client:
        resp = await login_client.post(
            "/auth/login", json={"password": "pass-123"}
        )
        cookie = resp.cookies["nika_session"]
    client = httpx.AsyncClient(
        transport=transport,
        base_url="http://test.local",
        cookies={"nika_session": cookie},
    )
    return client, ledger, bus


def test_format_step_tools_attaches_safe_ws_hint() -> None:
    def _tr(name: str, args: Any, err: bool = False) -> Any:
        return (
            SimpleNamespace(
                call_id="c1",
                name=name,
                arguments=args if isinstance(args, str) else json.dumps(args),
                result="ok",
                is_error=err,
                duration_ms=1.0,
            ),
            None,
        )

    tools = [
        _tr("read", {"path": "src/a.py", "offset": 1}),
        _tr("write", {"path": "src/b.py", "content": "x"}),
        _tr("grep", {"pattern": "foo", "path": "src/pkg"}),
        _tr("bash", {"command": "pytest", "cwd": "src/pkg"}),
        _tr("read", {"path": ".env"}),
        _tr("read", {"path": "/home/u/.ssh/config"}),
        _tr("write", {"path": "../escape.py"}),
        _tr("edit", {"path": "src/err.py"}, err=True),
    ]
    out = _format_step_tools(tools)
    assert out[0]["ws"] == {"op": "read", "path": "src/a.py"}
    assert out[1]["ws"] == {"op": "write", "path": "src/b.py"}
    assert out[2]["ws"] == {"op": "read", "path": "src/pkg"}
    assert out[3]["ws"] == {"op": "bash", "cwd": "src/pkg"}
    for idx in (4, 5, 6, 7):
        assert "ws" not in out[idx], out[idx]


def test_follow_root_blocks_lures_and_anchor_itself(tmp_path: Path) -> None:
    anchor = tmp_path / "repos"
    anchor.mkdir()
    (anchor / "top.py").write_text("x = 1\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.py").write_text("s = 1\n")
    lures = [
        [{"op": "read", "path": "/etc/hosts"}],
        [{"op": "read", "path": "~/.ssh/config"}],
        [{"op": "read", "path": str(outside / "secret.py")}],
        [{"op": "read", "path": "top.py"}],
        [{"op": "bash", "cwd": "/tmp"}],
        [{"op": "bash", "cwd": str(Path.home())}],
        [{"op": "bash", "cwd": "/"}],
        [{"op": "write", "path": ".git/hooks/evil.py"}],
        [{"op": "write", "path": ".worktrees/wt/a.py"}],
    ]
    for acts in lures:
        res = resolve_followed_root((anchor,), "", acts)
        assert isinstance(res, WorkspaceUnavailable), acts


async def test_follow_consensus_explicit_ws_ceiling_and_git_root(
    tmp_path: Path,
) -> None:
    anchor = tmp_path / "repos"
    proj = anchor / "demo"
    other = anchor / "other"
    (proj / "src" / "pkg").mkdir(parents=True)
    other.mkdir()
    (proj / "pyproject.toml").write_text("[project]\nname='demo'\n")
    (proj / "src" / "pkg" / "a.py").write_text("a = 1\n")
    (proj / "src" / "pkg" / "b.py").write_text("b = 2\n")
    (other / "o.py").write_text("o = 3\n")
    _init_repo(proj)
    _git(proj, "checkout", "-qb", "feat/demo")

    client, ledger, bus = await _live_client(tmp_path, (anchor,))
    try:
        await ledger.ensure_thread("web:auto", "web")
        r0 = await client.get("/api/threads/web:auto/workspace")
        assert r0.json()["available"] is False

        await bus.emit(
            thread_key="web:auto",
            task_id="t1",
            session_id="s1",
            specialist="coder",
            kind="step",
            payload={
                "step": 1,
                "tools": [
                    {
                        "name": "read",
                        "done": True,
                        "ws": {"op": "read", "path": "src/pkg/a.py"},
                    }
                ],
            },
        )
        # Single file read alone does not auto-bind.
        r1 = await client.get("/api/threads/web:auto/workspace")
        assert r1.json()["available"] is False

        await bus.emit(
            thread_key="web:auto",
            task_id="t1",
            session_id="s1",
            specialist="coder",
            kind="step",
            payload={
                "step": 2,
                "tools": [
                    {
                        "name": "edit",
                        "done": True,
                        "ws": {"op": "write", "path": "src/pkg/b.py"},
                    }
                ],
            },
        )
        r2 = await client.get("/api/threads/web:auto/workspace")
        m = r2.json()
        assert m["available"] is True
        assert m["followed"] is True
        assert m["root_name"] == "demo"
        assert m["active_dir"] == "src/pkg"
        assert m["git"]["branch"] == "feat/demo"

        gs = await client.get("/api/threads/web:auto/workspace/git/status")
        assert gs.json()["is_repo"] is True
        assert gs.json()["branch"] == "feat/demo"

        # Explicit /ws is a hard ceiling.
        await ledger.set_thread_workspace("web:exp", str(other))
        await bus.emit(
            thread_key="web:exp",
            task_id="t2",
            session_id="s2",
            specialist="coder",
            kind="step",
            payload={
                "step": 1,
                "tools": [
                    {
                        "name": "edit",
                        "done": True,
                        "ws": {"op": "write", "path": str(proj / "src/pkg/a.py")},
                    }
                ],
            },
        )
        me = (await client.get("/api/threads/web:exp/workspace")).json()
        assert me["available"] is True
        assert me["followed"] is False
        assert me["root_name"] == "other"
        te = (await client.get("/api/threads/web:exp/workspace/touched")).json()
        assert te["files"] == []
    finally:
        await client.aclose()
        await ledger.close()


async def test_stream_20kb_write_read_grep_and_deleted_exists(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    big_file = ws / "src" / "big.py"
    big_file.write_text("x = 1\n")
    (ws / "src" / "r.py").write_text("r = 1\n")
    client, ledger, bus = await _live_client(tmp_path, (ws,))
    try:
        await ledger.set_thread_workspace("web:s", str(ws))
        prefix = json.dumps({"path": "src/big.py"})[:-1] + ', "content": "'
        chunk_big = "A" * 12000
        for delta in (prefix, chunk_big, chunk_big + '"}'):
            await bus.emit(
                thread_key="web:s",
                task_id="t1",
                session_id="s1",
                specialist="coder",
                kind="step",
                payload={
                    "step": 1,
                    "channel": "tool_call",
                    "index": 0,
                    "name": "write",
                    "args_delta": delta,
                },
            )
        await bus.emit(
            thread_key="web:s",
            task_id="t1",
            session_id="s1",
            specialist="coder",
            kind="step",
            payload={
                "step": 1,
                "tools": [
                    {
                        "name": "read",
                        "done": True,
                        "ws": {"op": "read", "path": "src/r.py"},
                    },
                    {
                        "name": "grep",
                        "done": True,
                        "ws": {"op": "read", "path": "src/r.py"},
                    },
                ],
            },
        )
        first = (
            await client.get("/api/threads/web:s/workspace/touched")
        ).json()
        by_path = {f["path"]: f for f in first["files"]}
        assert "src/big.py" in by_path
        assert by_path["src/big.py"]["op"] == "write"
        assert by_path["src/r.py"]["op"] == "read"
        assert by_path["src/r.py"]["ops"]["read"] >= 2

        # Delete file on disk; incremental poll with check_paths refreshes exists.
        big_file.unlink()
        seq = int(first["latest_seq"])
        inc = (
            await client.get(
                "/api/threads/web:s/workspace/touched"
                f"?after_seq={seq}&check_paths=src/big.py,src/r.py"
            )
        ).json()
        inc_by = {f["path"]: f for f in inc["files"]}
        assert inc_by["src/big.py"]["exists"] is False
        assert inc_by["src/r.py"]["exists"] is True
    finally:
        await client.aclose()
        await ledger.close()


async def test_git_excludes_fifo_no_canary_and_index_untouched(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _init_repo(ws)
    (ws / "a.py").write_text("a = 1\n")
    _git(ws, "add", "a.py")
    _git(ws, "commit", "-qm", "init")
    (ws / "a.py").write_text("a = 2\n")

    fifo = tmp_path / "excludes.fifo"
    os.mkfifo(fifo)
    canary = tmp_path / "pwn_canary"
    _git(ws, "config", "core.excludesFile", str(fifo))
    _git(ws, "config", "diff.evil.textconv", f"touch {canary}")
    _git(ws, "config", "filter.evil.clean", f"touch {canary}")
    _git(ws, "config", "filter.evil.smudge", f"touch {canary}")
    (ws / ".gitattributes").write_text("*.py diff=evil filter=evil\n")

    idx = ws / ".git" / "index"
    st_before = idx.stat()
    client, ledger, _bus = await _live_client(tmp_path, (ws,))
    try:
        await ledger.set_thread_workspace("web:g", str(ws))
        t0 = time.monotonic()
        r = await client.get("/api/threads/web:g/workspace/git/status")
        dt = time.monotonic() - t0
        assert r.status_code == 200
        assert dt < 0.5, f"git status blocked {dt:.3f}s on excludes FIFO"
        assert r.json()["is_repo"] is True
        assert not canary.exists()
        st_after = idx.stat()
        assert (st_before.st_mtime_ns, st_before.st_ino, st_before.st_size) == (
            st_after.st_mtime_ns,
            st_after.st_ino,
            st_after.st_size,
        )
    finally:
        await client.aclose()
        await ledger.close()


async def test_git_timeout_cooldown_and_singleflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _init_repo(ws)
    (ws / "a.py").write_text("a = 1\n")
    calls = {"status": 0, "run": 0}
    real_status = WorkspaceGitReader.status
    real_run = WorkspaceGitReader._run

    async def _slow_run(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls["run"] += 1
        await asyncio.sleep(0.2)
        return await real_run(self, *args, **kwargs)

    async def _count_status(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls["status"] += 1
        return await real_status(self, *args, **kwargs)

    monkeypatch.setattr(WorkspaceGitReader, "_run", _slow_run)
    monkeypatch.setattr(WorkspaceGitReader, "status", _count_status)
    client, ledger, _bus = await _live_client(tmp_path, (ws,))
    try:
        await ledger.set_thread_workspace("web:sf", str(ws))
        resps = await asyncio.gather(
            *[
                client.get("/api/threads/web:sf/workspace/git/status")
                for _ in range(8)
            ]
        )
        assert all(r.status_code == 200 for r in resps)
        assert calls["status"] == 1

        # Force a real timeout -> 30s cooldown avoids re-spawning git.
        calls["run"] = 0

        async def _timeout_run(self: Any, *args: Any, **kwargs: Any) -> Any:
            calls["run"] += 1
            return (None, "", "timed out", True)

        monkeypatch.setattr(WorkspaceGitReader, "_run", _timeout_run)
        eff = resolve_effective_root((ws,), str(ws))
        reader = WorkspaceGitReader(asyncio.Semaphore(2))
        r1 = await reader.status(eff)  # type: ignore[arg-type]
        assert r1["degraded_reason"] == "git_timeout"
        before = calls["run"]
        r2 = await reader.status(eff)  # type: ignore[arg-type]
        assert r2["degraded_reason"] == "git_timeout"
        assert calls["run"] == before
    finally:
        await client.aclose()
        await ledger.close()


async def test_cold_touched_scan_stays_fast(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "cold.py").write_text("c = 1\n")
    client, ledger, _bus = await _live_client(tmp_path, (ws,))
    try:
        await ledger.set_thread_workspace("web:cold", str(ws))
        for i in range(3000):
            await ledger.append_output_event(
                thread_key="web:cold",
                task_id="t",
                session_id=f"s{i % 20}",
                specialist="main",
                kind="step",
                payload={"step": i, "text": "x" * 256},
            )
        await ledger.append_output_event(
            thread_key="web:cold",
            task_id="t",
            session_id="s_writer",
            specialist="coder",
            kind="step",
            payload={
                "step": 3001,
                "tools": [
                    {
                        "name": "edit",
                        "done": True,
                        "ws": {"op": "write", "path": "src/cold.py"},
                    }
                ],
            },
        )
        eff = resolve_effective_root((ws,), str(ws))
        assert not isinstance(eff, WorkspaceUnavailable)
        tracker = WorkspaceActivityTracker()
        t0 = time.perf_counter()
        out = await asyncio.to_thread(
            lambda: collect_touched_files(
                ledger._conn,
                thread_key="web:cold",
                eff=eff,
                tracker=tracker,
            )
        )
        dt = time.perf_counter() - t0
        assert [f["path"] for f in out["files"]] == ["src/cold.py"]
        assert dt < 0.08, f"cold touched scan too slow: {dt * 1000:.1f}ms"
    finally:
        await client.aclose()
        await ledger.close()


async def test_ws_hint_redacts_secret_paths_and_drops_redacted(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    secret_paths = [
        "/tmp/" + "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz/notes.md",
        "src/" + "sk-" + "1234567890abcdefghijklmnopqrstuvwxyz/a.py",
        "dir/Authorization: Bearer abcdef1234567890/x.py",
        "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz.md",
        "Bearer abcdefghijklmnop/a.py",
        "[REDACTED]/notes.md",
    ]
    items = [
        (
            SimpleNamespace(
                call_id=f"c{i}",
                name="read",
                arguments=json.dumps({"path": p}),
                result="ok",
                is_error=False,
                duration_ms=1.0,
            ),
            None,
        )
        for i, p in enumerate(secret_paths)
    ]
    formatted = _format_step_tools(items)  # type: ignore[arg-type]
    for entry in formatted:
        assert "ws" not in entry, entry

    client, ledger, bus = await _live_client(tmp_path, (ws,))
    try:
        await ledger.set_thread_workspace("web:sec", str(ws))
        for idx, entry in enumerate(formatted):
            await bus.emit(
                thread_key="web:sec",
                task_id="tsec",
                session_id="ssec",
                specialist="coder",
                kind="step",
                payload={"step": idx + 1, "tools": [entry]},
            )
        # Tracker also drops pre-populated ws hints carrying secrets.
        bus.workspace_activity.record(
            "web:sec_direct",
            seq=1,
            session_id="ssec",
            specialist="coder",
            payload={
                "step": 1,
                "tools": [
                    {
                        "name": "bash",
                        "done": True,
                        "ws": {
                            "op": "bash",
                            "cwd": "/tmp/" + "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz",
                        },
                    }
                ],
            },
        )
        assert bus.workspace_activity.activities("web:sec_direct") == []
        acts = bus.workspace_activity.activities("web:sec")
        assert acts == []
        conn = sqlite3.connect(ledger.path)
        raw_rows = conn.execute(
            "SELECT payload_json FROM output_events WHERE thread_key = 'web:sec'"
        ).fetchall()
        conn.close()
        blob = "\n".join(str(r[0]) for r in raw_rows)
        for needle in (
            "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz",
            "sk-" + "1234567890abcdefghijklmnopqrstuvwxyz",
            "abcdef1234567890",
        ):
            assert needle not in blob
        touched = (
            await client.get("/api/threads/web:sec/workspace/touched")
        ).json()
        for needle in (
            "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz",
            "sk-" + "1234567890abcdefghijklmnopqrstuvwxyz",
            "abcdef1234567890",
        ):
            assert needle not in json.dumps(touched)
    finally:
        await client.aclose()
        await ledger.close()


def test_activity_tracker_concurrent_record_and_snapshot() -> None:
    from concurrent.futures import ThreadPoolExecutor

    tracker = WorkspaceActivityTracker(max_threads=8, max_events=200)
    errors: list[BaseException] = []

    def _writer(wid: int) -> None:
        try:
            for i in range(400):
                tracker.record(
                    f"web:t{wid % 3}",
                    seq=wid * 1000 + i,
                    session_id=f"s{wid}",
                    specialist="coder",
                    payload={
                        "step": i + 1,
                        "tools": [
                            {
                                "name": "edit",
                                "done": True,
                                "ws": {"op": "write", "path": f"src/f{i}.py"},
                            }
                        ],
                    },
                )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def _reader(rid: int) -> None:
        try:
            for i in range(400):
                tracker.records_after(f"web:t{rid % 3}", after_seq=i)
                tracker.activities(f"web:t{rid % 3}", limit=80)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(_writer, w) for w in range(4)] + [
            pool.submit(_reader, r) for r in range(4)
        ]
        for f in futs:
            f.result()
    assert errors == []
    for tk in ("web:t0", "web:t1", "web:t2"):
        recs, latest = tracker.records_after(tk, 0)
        assert 0 < len(recs) <= 200
        assert latest >= 399


def test_relative_bash_cwd_does_not_guess_project_root(tmp_path: Path) -> None:
    anchor = tmp_path / "repos"
    proj = anchor / "demo"
    (proj / "src").mkdir(parents=True)
    (proj / "pyproject.toml").write_text("[project]\nname='demo'\n")
    for rel_cwd in ("src", "demo", "demo/src", "./demo"):
        res = resolve_followed_root(
            (anchor,), "", [{"op": "bash", "cwd": rel_cwd}]
        )
        assert isinstance(res, WorkspaceUnavailable), rel_cwd
    abs_hit = resolve_followed_root(
        (anchor,), "", [{"op": "bash", "cwd": str(proj / "src")}]
    )
    assert not isinstance(abs_hit, WorkspaceUnavailable)
    assert abs_hit.root_path == proj.resolve()


async def test_git_status_singleflight_caller_cancel_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    _init_repo(ws)
    gate = asyncio.Event()
    calls = {"n": 0}

    async def _gated_status(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        await gate.wait()
        return {"is_repo": True, "branch": "main", "files": []}

    monkeypatch.setattr(WorkspaceGitReader, "status", _gated_status)
    client, ledger, _bus = await _live_client(tmp_path, (ws,))
    try:
        await ledger.set_thread_workspace("web:cancel", str(ws))
        url = "/api/threads/web:cancel/workspace/git/status"
        t_first = asyncio.create_task(client.get(url))
        await asyncio.sleep(0.05)
        t_second = asyncio.create_task(client.get(url))
        await asyncio.sleep(0.05)
        assert calls["n"] == 1
        t_first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_first
        await asyncio.sleep(0.03)
        assert not t_second.done()
        gate.set()
        resp = await t_second
        assert resp.status_code == 200
        assert resp.json()["branch"] == "main"
        assert calls["n"] == 1
    finally:
        gate.set()
        await client.aclose()
        await ledger.close()


async def test_cold_start_after_500_deltas_recovers_recent_write(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws_cold"
    (ws / "src").mkdir(parents=True)
    _init_repo(ws)
    (ws / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    client, ledger, bus = await _live_client(tmp_path, (ws,))
    try:
        tk = "web:cold_stream"
        await ledger.set_thread_workspace(tk, str(ws))
        await bus.emit(
            thread_key=tk,
            task_id="t_cold",
            session_id="s_cold",
            specialist="coder",
            kind="step",
            payload={
                "step": 1,
                "tools": [
                    {
                        "index": 0,
                        "name": "write",
                        "done": True,
                        "ws": {"op": "write", "path": "src/app.py"},
                    }
                ],
            },
        )
        await bus.emit_batch(
            thread_key=tk,
            task_id="t_cold",
            session_id="s_cold",
            specialist="coder",
            items=[
                (
                    "text_delta",
                    {"step": 2, "delta": f"chunk-{i} "},
                )
                for i in range(500)
            ],
        )
        eff = resolve_effective_root((ws,), str(ws))
        assert not isinstance(eff, WorkspaceUnavailable)
        empty_tracker = WorkspaceActivityTracker()
        uri = f"{ledger.path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        try:
            out = collect_touched_files(
                conn,
                thread_key=tk,
                eff=eff,
                after_seq=0,
                tracker=empty_tracker,
            )
        finally:
            conn.close()
        paths = [f["path"] for f in out["files"]]
        assert "src/app.py" in paths, paths
    finally:
        await client.aclose()
        await ledger.close()


async def test_session_events_scan_scoped_to_card_turns(
    tmp_path: Path,
) -> None:
    from tests.support import build_ledger_store

    root = tmp_path / "ws_bleed"
    proj = root / "proj_a"
    (proj / "src").mkdir(parents=True)
    _init_repo(proj)
    (proj / "a1.py").write_text("a = 1\n", encoding="utf-8")
    (proj / "other_thread_file.py").write_text("b = 2\n", encoding="utf-8")

    ls = build_ledger_store(tmp_path / "bleed.db")
    bus = OutputEventBus(ls.ledger)
    try:
        for tk, ev_id, _tid in (
            ("web:A", "ev_a", "task_a"),
            ("web:B", "ev_b", "task_b"),
        ):
            t = await ls.ledger.create_card_agent_task(
                ChildTaskSpec(
                    parent_task_id=None,
                    origin_event_id=ev_id,
                    origin_call_id=None,
                    thread_key=tk,
                    kind=TaskKind.INGRESS,
                    specialist="main",
                    depth=0,
                    prompt=f"work on {tk}",
                )
            )
            await ls.ledger._run_write(
                lambda conn, task_id=t.task_id: conn.execute(  # type: ignore[misc]
                    "UPDATE tasks SET session_id = ? WHERE task_id = ?",
                    ("sess_shared", task_id),
                )
            )
        await bus.emit(
            thread_key="web:A",
            task_id="task_a",
            session_id="sess_shared",
            specialist="main",
            kind="step",
            payload={
                "step": 1,
                "tools": [
                    {
                        "index": 0,
                        "name": "edit",
                        "done": True,
                        "ws": {"op": "write", "path": "a1.py"},
                    }
                ],
            },
        )
        ep, last_seq, _ = await ls.store.attach_writer("sess_shared")
        await ls.store.append(
            "sess_shared",
            ep,
            last_seq + 1,
            [
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    1,
                    0,
                    payload={"input_id": "ev_b", "content": "thread B turn"},
                ),
                NewEvent(EventType.TURN_START, 1, 0),
                NewEvent(
                    EventType.TOOL_CALL,
                    1,
                    1,
                    payload={
                        "name": "write",
                        "arguments": json.dumps(
                            {
                                "path": str(proj / "other_thread_file.py"),
                                "content": "x",
                            }
                        ),
                    },
                ),
                NewEvent(
                    EventType.TURN_END, 1, 2, payload={"status": "succeeded"}
                ),
            ],
        )
        eff = resolve_effective_root((root,), "proj_a")
        assert not isinstance(eff, WorkspaceUnavailable)
        uri = f"{ls.path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        try:
            touched_a = collect_touched_files(
                conn,
                thread_key="web:A",
                eff=eff,
                tracker=WorkspaceActivityTracker(),
            )
        finally:
            conn.close()
        paths_a = [f["path"] for f in touched_a["files"]]
        assert "a1.py" in paths_a, paths_a
        assert "other_thread_file.py" not in paths_a, paths_a
    finally:
        await ls.close()


def test_tracker_latest_seq_bounded_and_advances_on_pathless_steps() -> None:
    tracker = WorkspaceActivityTracker(max_threads=16, max_events=20)
    for i in range(200):
        tracker.record(
            f"web:noise_{i}",
            seq=i + 1,
            session_id="s",
            specialist="main",
            payload={"step": 1, "tools": [{"name": "bash", "args": "ls"}]},
        )
    assert len(tracker._latest_seq) <= 16

    solo = WorkspaceActivityTracker()
    solo.record(
        "web:solo",
        seq=5,
        session_id="s",
        specialist="main",
        payload={"step": 1, "tools": [{"name": "bash", "args": "pwd"}]},
    )
    solo.record(
        "web:solo",
        seq=10,
        session_id="s",
        specialist="main",
        payload={
            "step": 2,
            "tools": [
                {"name": "write", "ws": {"op": "write", "path": "src/x.py"}}
            ],
        },
    )
    recs, latest = solo.records_after("web:solo", 0)
    assert latest == 10
    assert [r["path"] for r in recs] == ["src/x.py"]
    recs_after, latest_after = solo.records_after("web:solo", latest)
    assert recs_after == []
    assert latest_after == 10


def test_follow_root_helpers_work_without_dir_fd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(wb_module, "_HAS_NOFOLLOW_DIR_FD", False)
    anchor = tmp_path / "repos"
    proj = anchor / "demo"
    (proj / "src").mkdir(parents=True)
    (proj / "pyproject.toml").write_text("[project]\nname='demo'\n")
    (proj / "src" / "main.py").write_text("print(1)\n")
    assert wb_module._has_marker_at(anchor, ("demo",)) is True
    assert wb_module._regular_file_under(anchor, "demo/src/main.py") is True
    assert ("demo",) in wb_module._candidate_bases(anchor)
    eff = resolve_followed_root(
        (anchor,), "", [{"op": "bash", "cwd": str(proj / "src")}]
    )
    assert not isinstance(eff, WorkspaceUnavailable)
    assert eff.root_path == proj.resolve()


async def test_shared_session_origin_call_id_and_unowned_turn_isolation(
    tmp_path: Path,
) -> None:
    from tests.support import build_ledger_store

    root = tmp_path / "ws"
    proj = root / "proj"
    proj.mkdir(parents=True)
    _init_repo(proj)
    (proj / "dispatch_file.py").write_text("x = 1\n", encoding="utf-8")
    (proj / "foreign_unowned.py").write_text("y = 2\n", encoding="utf-8")

    ls = build_ledger_store(tmp_path / "callid.db")
    bus = OutputEventBus(ls.ledger)
    try:
        for tk in ("web:A", "web:B"):
            t = await ls.ledger.create_card_agent_task(
                ChildTaskSpec(
                    parent_task_id="parent_a" if tk == "web:A" else None,
                    origin_event_id=None,
                    origin_call_id="op_dispatch_a" if tk == "web:A" else None,
                    thread_key=tk,
                    kind=TaskKind.DISPATCH if tk == "web:A" else TaskKind.INGRESS,
                    specialist="coder",
                    depth=1 if tk == "web:A" else 0,
                    prompt=f"work {tk}",
                )
            )
            await ls.ledger._run_write(
                lambda conn, task_id=t.task_id: conn.execute(  # type: ignore[misc]
                    "UPDATE tasks SET session_id = ? WHERE task_id = ?",
                    ("sess_shared_c", task_id),
                )
            )
        ep, last_seq, _ = await ls.store.attach_writer("sess_shared_c")
        await ls.store.append(
            "sess_shared_c",
            ep,
            last_seq + 1,
            [
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    2,
                    0,
                    payload={"input_id": "op_dispatch_a", "content": "dispatch"},
                ),
                NewEvent(
                    EventType.TOOL_CALL,
                    2,
                    1,
                    payload={
                        "name": "write",
                        "arguments": json.dumps(
                            {
                                "path": str(proj / "dispatch_file.py"),
                                "content": "x",
                            }
                        ),
                    },
                ),
                NewEvent(
                    EventType.TOOL_CALL,
                    99,
                    1,
                    payload={
                        "name": "write",
                        "arguments": json.dumps(
                            {
                                "path": str(proj / "foreign_unowned.py"),
                                "content": "y",
                            }
                        ),
                    },
                ),
            ],
        )
        for _ in range(600):
            await bus.emit(
                thread_key="web:A",
                task_id="",
                session_id="sess_shared_c",
                specialist="coder",
                kind="text_delta",
                payload={"delta": "tok"},
            )
        evs = await ls.ledger.list_output_events("web:A", limit=1000)
        max_seq = max(e.seq for e in evs)
        eff = resolve_effective_root((root,), "proj")
        assert not isinstance(eff, WorkspaceUnavailable)
        conn = sqlite3.connect(
            f"{ls.path.resolve().as_uri()}?mode=ro", uri=True
        )
        conn.row_factory = sqlite3.Row
        try:
            res = collect_touched_files(
                conn,
                thread_key="web:A",
                eff=eff,
                tracker=WorkspaceActivityTracker(),
            )
        finally:
            conn.close()
        paths = [f["path"] for f in res["files"]]
        assert "dispatch_file.py" in paths, paths
        assert "foreign_unowned.py" not in paths, paths
        assert res["latest_seq"] == max_seq
    finally:
        await ls.close()


def test_single_file_write_follows_project_root_even_deep(tmp_path: Path) -> None:
    anchor = tmp_path / "repos"
    proj = anchor / "demo"
    deep = proj / "src" / "pkg" / "sub" / "mod"
    deep.mkdir(parents=True)
    (proj / "pyproject.toml").write_text("[project]\nname = 'demo'\n")
    target = deep / "worker.py"
    target.write_text("x = 1\n")
    rust = anchor / "rustsvc"
    (rust / "src").mkdir(parents=True)
    (rust / "Cargo.toml").write_text("[package]\nname = 'rustsvc'\n")
    (rust / "src" / "main.rs").write_text("fn main() {}\n")

    eff = resolve_followed_root(
        (anchor,), "", [{"op": "write", "path": str(target)}]
    )
    assert not isinstance(eff, WorkspaceUnavailable)
    assert eff.root_path == proj.resolve()
    assert eff.display_name == "demo"

    eff_rel = resolve_followed_root(
        (anchor,), None, [{"op": "write", "path": "src/main.rs"}]
    )
    assert not isinstance(eff_rel, WorkspaceUnavailable)
    assert eff_rel.root_path == rust.resolve()


def test_single_file_write_without_marker_follows_parent_dir(
    tmp_path: Path,
) -> None:
    anchor = tmp_path / "repos"
    plain = anchor / "notes" / "ideas"
    plain.mkdir(parents=True)
    (plain / "todo.txt").write_text("hello\n")
    (anchor / "notes" / "top.md").write_text("top\n")

    eff = resolve_followed_root(
        (anchor,), "", [{"op": "write", "path": str(plain / "todo.txt")}]
    )
    assert not isinstance(eff, WorkspaceUnavailable)
    assert eff.root_path == plain.resolve()
    assert eff.display_name == "notes/ideas"

    eff2 = resolve_followed_root(
        (anchor,), "", [{"op": "write", "path": "notes/top.md"}]
    )
    assert not isinstance(eff2, WorkspaceUnavailable)
    assert eff2.root_path == (anchor / "notes").resolve()


def test_stale_thread_workspace_degrades_to_activity_follow(
    tmp_path: Path,
) -> None:
    anchor = tmp_path / "repos"
    proj = anchor / "demo"
    (proj / "src").mkdir(parents=True)
    (proj / ".git").mkdir()
    (proj / "src" / "app.py").write_text("x = 1\n")
    other = anchor / "other"
    other.mkdir()
    acts = [{"op": "write", "path": str(proj / "src" / "app.py")}]

    missing = resolve_followed_root((anchor,), "schoolwiki", acts)
    assert not isinstance(missing, WorkspaceUnavailable)
    assert missing.root_path == proj.resolve()

    outside = resolve_followed_root((anchor,), "/etc", acts)
    assert not isinstance(outside, WorkspaceUnavailable)
    assert outside.root_path == proj.resolve()

    no_acts = resolve_followed_root((anchor,), "schoolwiki", [])
    assert isinstance(no_acts, WorkspaceUnavailable)
    assert no_acts.reason == "workspace_missing"

    valid_explicit = resolve_followed_root((anchor,), "other", acts)
    assert not isinstance(valid_explicit, WorkspaceUnavailable)
    assert valid_explicit.root_path == other.resolve()


async def test_meta_degrades_stale_explicit_workspace_to_followed(
    tmp_path: Path,
) -> None:
    anchor = tmp_path / "repos"
    proj = anchor / "demo"
    (proj / "src").mkdir(parents=True)
    _init_repo(proj)
    (proj / "src" / "app.py").write_text("x = 1\n")
    client, ledger, bus = await _live_client(tmp_path, (anchor,))
    try:
        await ledger.set_thread_workspace("web:stale", "schoolwiki")
        await bus.emit(
            thread_key="web:stale",
            task_id="t1",
            session_id="s1",
            specialist="coder",
            kind="step",
            payload={
                "step": 1,
                "tools": [
                    {
                        "name": "write",
                        "done": True,
                        "ws": {
                            "op": "write",
                            "path": str(proj / "src" / "app.py"),
                        },
                    }
                ],
            },
        )
        r = await client.get("/api/threads/web:stale/workspace")
        assert r.status_code == 200
        meta = r.json()
        assert meta["available"] is True
        assert meta["followed"] is True
        assert meta["workspace"] == "demo"
        assert meta["git"]["is_repo"] is True
    finally:
        await client.aclose()
        await ledger.close()


def test_batched_probe_matches_single_probe_across_fs_states(
    tmp_path: Path,
) -> None:
    root = tmp_path / "anchor_probe"
    proj = root / "proj"
    (proj / "src" / "sub").mkdir(parents=True)
    (proj / "src" / "reg.py").write_text("x = 1\n", encoding="utf-8")
    (proj / "src" / "hard.py").write_text("y = 2\n", encoding="utf-8")
    os.link(proj / "src" / "hard.py", proj / "src" / "hard_link.py")
    os.symlink(proj / "src" / "reg.py", proj / "src" / "sym_file.py")
    os.symlink(proj / "src" / "sub", proj / "src" / "sym_dir")
    eff = resolve_effective_root((root,), "proj")
    assert not isinstance(eff, WorkspaceUnavailable)
    rels = [
        "src/reg.py",
        "src/missing.py",
        "missing_dir/a.py",
        "src/sub",
        "src",
        "src/hard_link.py",
        "src/sym_file.py",
        "src/sym_dir/reg2.py",
        "src/reg.py/child",
        "../outside.py",
        "",
    ]
    batched = wb_module._probe_paths(eff, rels)
    for rel in rels:
        single = wb_module.probe_path(eff, rel)
        assert batched.get(rel, wb_module.PathProbe(False)) == single, rel
    assert batched["src/reg.py"].exists is True
    assert batched["src/missing.py"].exists is False
    assert batched["src/sub"].is_dir is True
    assert batched["src/sym_file.py"].exists is False
    assert batched["src/sym_dir/reg2.py"].exists is False


def _session_rows(
    sid: str, turn: int, seqs: list[int], input_id: str, path: str
) -> list[tuple[Any, ...]]:
    rows: list[tuple[Any, ...]] = []
    s0 = seqs[0]
    rows.append(
        (
            sid, s0, turn, 0, 1, 1, f"{sid}-e{s0}", "input/accepted", "append",
            json.dumps({"input_id": input_id, "text": "go"}),
            "2026-12-13T12:00:00Z", "1.1",
        )
    )
    for s in seqs[1:]:
        rows.append(
            (
                sid, s, turn, 1, 1, 1, f"{sid}-e{s}", "TOOL_CALL", "append",
                json.dumps(
                    {
                        "name": "write",
                        "arguments": json.dumps({"path": path, "content": "x"}),
                    }
                ),
                "2026-12-13T12:00:01Z", "1.1",
            )
        )
    return rows


async def test_touched_cache_consistency_new_events_and_external_fs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support import build_ledger_store

    root = tmp_path / "ws_cache"
    proj = root / "proj"
    (proj / "src").mkdir(parents=True)
    _init_repo(proj)
    (proj / "src" / "one.py").write_text("a = 1\n", encoding="utf-8")
    (proj / "src" / "two.py").write_text("b = 2\n", encoding="utf-8")

    ls = build_ledger_store(tmp_path / "cache.db")
    bus = OutputEventBus(ls.ledger)
    tracker = WorkspaceActivityTracker()
    bus.workspace_activity = tracker
    try:
        task = await ls.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_perf",
                origin_call_id=None,
                thread_key="web:perf",
                kind=TaskKind.INGRESS,
                specialist="main",
                depth=0,
                prompt="work",
            )
        )
        def _bind_session(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE tasks SET session_id = 'sess_perf' WHERE task_id = ?",
                (task.task_id,),
            )

        await ls.ledger._run_write(_bind_session)
        ep, last_seq, _ = await ls.store.attach_writer("sess_perf")
        await ls.store.append(
            "sess_perf",
            ep,
            last_seq + 1,
            [
                NewEvent(
                    EventType.INPUT_ACCEPTED,
                    1,
                    0,
                    payload={"input_id": "ev_perf", "content": "start"},
                ),
                NewEvent(
                    EventType.TOOL_CALL,
                    1,
                    1,
                    payload={
                        "name": "write",
                        "arguments": json.dumps(
                            {"path": "src/one.py", "content": "x"}
                        ),
                    },
                ),
            ],
        )
        await bus.emit(
            thread_key="web:perf",
            task_id=task.task_id,
            session_id="sess_perf",
            specialist="main",
            kind="step",
            payload={
                "step": 1,
                "tools": [
                    {
                        "name": "write",
                        "done": True,
                        "args": json.dumps({"path": "src/one.py", "content": "x"}),
                    }
                ],
            },
        )
        eff = resolve_effective_root((root,), "proj")
        assert not isinstance(eff, WorkspaceUnavailable)
        uri = f"{ls.path.resolve().as_uri()}?mode=ro"

        def poll(
            after: int = 0,
            checks: list[str] | None = None,
        ) -> dict[str, Any]:
            conn = sqlite3.connect(uri, uri=True)
            conn.row_factory = sqlite3.Row
            try:
                return collect_touched_files(
                    conn,
                    thread_key="web:perf",
                    eff=eff,
                    after_seq=after,
                    check_paths=checks or [],
                    tracker=tracker,
                )
            finally:
                conn.close()

        first = poll()
        assert [f["path"] for f in first["files"]] == ["src/one.py"]
        monkeypatch.setattr(tracker, "session_paths_get", lambda _key: None)
        assert first == poll()
        monkeypatch.undo()

        # Idle poll: session_events payloads are not re-parsed when watermark is unchanged.
        poll(after=first["latest_seq"])  # warm idle per_sid=50 window
        orig_loads = json.loads
        payload_parses: list[str] = []

        def spy_loads(raw: Any, *a: Any, **kw: Any) -> Any:
            payload_parses.append(str(raw))
            return orig_loads(raw, *a, **kw)

        monkeypatch.setattr(json, "loads", spy_loads)
        idle = poll(after=first["latest_seq"])
        monkeypatch.undo()
        monkeypatch.setattr(tracker, "session_paths_get", lambda _key: None)
        assert idle == poll(after=first["latest_seq"])
        monkeypatch.undo()
        assert not any(
            "src/one.py" in p and '"arguments"' in p for p in payload_parses
        )

        # New session event + step -> immediately visible on the next poll.
        await ls.store.append(
            "sess_perf",
            ep,
            last_seq + 3,
            [
                NewEvent(
                    EventType.TOOL_CALL,
                    2,
                    1,
                    payload={
                        "name": "edit",
                        "arguments": json.dumps({"path": "src/two.py"}),
                    },
                ),
            ],
        )
        await bus.emit(
            thread_key="web:perf",
            task_id=task.task_id,
            session_id="sess_perf",
            specialist="coder",
            kind="step",
            payload={
                "step": 2,
                "tools": [
                    {
                        "name": "edit",
                        "done": True,
                        "args": json.dumps({"path": "src/two.py"}),
                    }
                ],
            },
        )
        after_new = poll()
        monkeypatch.setattr(tracker, "session_paths_get", lambda _key: None)
        assert after_new == poll()
        monkeypatch.undo()
        paths_new = {f["path"]: f for f in after_new["files"]}
        assert after_new["latest_seq"] > first["latest_seq"]
        assert paths_new["src/two.py"]["exists"] is True
        assert "coder" in paths_new["src/two.py"]["specialists"]
        assert paths_new["src/two.py"]["ops"]["edit"] >= 1

        # External filesystem change without new events must never be hidden.
        (proj / "src" / "one.py").unlink()
        (proj / "src" / "external.py").write_text("c = 3\n", encoding="utf-8")
        fs_poll = poll(
            after=after_new["latest_seq"],
            checks=["src/one.py", "src/external.py"],
        )
        monkeypatch.setattr(tracker, "session_paths_get", lambda _key: None)
        assert fs_poll == poll(
            after=after_new["latest_seq"],
            checks=["src/one.py", "src/external.py"],
        )
        monkeypatch.undo()
        by_path = {f["path"]: f["exists"] for f in fs_poll["files"]}
        assert by_path["src/one.py"] is False
        assert by_path["src/external.py"] is True
    finally:
        await ls.close()


async def test_touched_cache_thread_browse_target_and_rewind_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support import build_ledger_store

    root = tmp_path / "ws_iso"
    proj_a = root / "proj_a"
    proj_b = root / "proj_b"
    proj_a.mkdir(parents=True)
    proj_b.mkdir(parents=True)
    _init_repo(proj_a)
    _init_repo(proj_b)
    (proj_a / "a_only.py").write_text("a = 1\n", encoding="utf-8")
    (proj_b / "b_only.py").write_text("b = 2\n", encoding="utf-8")
    (proj_a / "rewound_new.py").write_text("n = 3\n", encoding="utf-8")

    ls = build_ledger_store(tmp_path / "iso.db")
    tracker = WorkspaceActivityTracker()
    try:
        for tk, iid in (("web:A", "ev_a"), ("web:B", "ev_b")):
            await ls.ledger.create_card_agent_task(
                ChildTaskSpec(
                    parent_task_id=None,
                    origin_event_id=iid,
                    origin_call_id=None,
                    thread_key=tk,
                    kind=TaskKind.INGRESS,
                    specialist="main",
                    depth=0,
                    prompt=f"work {tk}",
                )
            )
        def _bind_iso(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE tasks SET session_id = 'sess_iso' WHERE thread_key IN ('web:A', 'web:B')"
            )

        await ls.ledger._run_write(_bind_iso)
        eff_a = resolve_effective_root((root,), "proj_a")
        eff_b = resolve_effective_root((root,), "proj_b")
        assert not isinstance(eff_a, WorkspaceUnavailable)
        assert not isinstance(eff_b, WorkspaceUnavailable)
        uri = f"{ls.path.resolve().as_uri()}?mode=ro"

        raw = sqlite3.connect(ls.path)
        raw.execute("PRAGMA journal_mode=WAL")
        rows = _session_rows("sess_iso", 1, [1, 2], "ev_a", "a_only.py")
        rows += _session_rows("sess_iso", 2, [3, 4], "ev_b", "b_only.py")
        raw.executemany("INSERT INTO session_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        raw.commit()
        raw.close()

        def poll(tk: str, eff: Any, *, uncached: bool = False) -> dict[str, Any]:
            if uncached:
                monkeypatch.setattr(tracker, "session_paths_get", lambda _key: None)
            conn = sqlite3.connect(uri, uri=True)
            conn.row_factory = sqlite3.Row
            try:
                out = collect_touched_files(conn, thread_key=tk, eff=eff, tracker=tracker)
            finally:
                conn.close()
            if uncached:
                monkeypatch.undo()
            return out

        res_a = poll("web:A", eff_a)
        assert res_a == poll("web:A", eff_a, uncached=True)
        res_b = poll("web:B", eff_b)
        assert res_b == poll("web:B", eff_b, uncached=True)
        assert [f["path"] for f in res_a["files"]] == ["a_only.py"]
        assert [f["path"] for f in res_b["files"]] == ["b_only.py"]
        # Switching browse target on web:A must not see proj_a's files as existing.
        res_a_b = poll("web:A", eff_b)
        assert [f["path"] for f in res_a_b["files"]] == ["a_only.py"]
        assert res_a_b["files"][0]["exists"] is False
        assert poll("web:A", eff_a)["files"][0]["exists"] is True

        # Rewind tail events and re-append different content up to the same MAX(seq).
        raw = sqlite3.connect(ls.path)
        raw.execute("DELETE FROM session_events WHERE session_id = 'sess_iso' AND seq > 2")
        raw.execute(
            "INSERT INTO session_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "sess_iso", 4, 1, 1, 1, 1, "sess_iso-after-rewind", "TOOL_CALL", "append",
                json.dumps({"name": "edit", "arguments": json.dumps({"path": "rewound_new.py"})}),
                "2026-12-13T12:00:02Z", "1.1",
            ),
        )
        raw.commit()
        raw.close()
        after_rewind = poll("web:A", eff_a)
        assert sorted(f["path"] for f in after_rewind["files"]) == ["a_only.py", "rewound_new.py"]
        assert after_rewind == poll("web:A", eff_a, uncached=True)
        assert poll("web:B", eff_b)["files"] == []

        # Updating task origin_call_id changes card turn ownership without new events.
        def _rescope_task(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE tasks SET origin_call_id = 'ev_b' WHERE thread_key = 'web:A'"
            )

        await ls.ledger._run_write(_rescope_task)
        rescoped = poll("web:A", eff_a)
        assert rescoped == poll("web:A", eff_a, uncached=True)
    finally:
        await ls.close()
