"""Issue #32: workspace selector + Device Link per-thread default device."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from nika.config import DeviceLinkConfig
from nika.contracts import (
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    SessionIdentity,
    TaskKind,
)
from nika.core.tools import NikaToolRuntime
from nika.memory.memory_prefix import SoftAwareness, format_soft_awareness
from nika.proc import BoundedProcessResult
from nika.runtime.fork_ops import fork_thread
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import SCHEMA_VERSION
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from nika.workspace.device_link import DeviceLinkRunner
from nika.workspace.plan_mode import register_plan_tools
from nika.workspace.workspace import (
    BASH_SPEC,
    WorkspaceMount,
    register_workspace_tools,
)
from tests.support import STATIC_URI as _STATIC
from tests.support import build_ledger_store, init_git_repo, run_web_module
from tests.support.browser import chromium_bin


@dataclass
class _FakeDl:
    results: list[BoundedProcessResult] = field(default_factory=list)
    calls: list[tuple[str, ...]] = field(default_factory=list)
    delay: float = 0.0

    async def __call__(
        self,
        argv: Any,
        *,
        env: Any,
        max_seconds: float,
        cancel: asyncio.Event | None,
        max_output_bytes: int,
    ) -> BoundedProcessResult:
        del env, max_output_bytes
        self.calls.append(tuple(argv))
        if self.delay > 0:
            try:
                await asyncio.sleep(min(self.delay, max_seconds + 0.5))
            except asyncio.CancelledError:
                return BoundedProcessResult(-9, "", "", cancelled=True)
            if self.delay > max_seconds:
                return BoundedProcessResult(-9, "", "", timed_out=True)
        if not self.results:
            return BoundedProcessResult(1, "", "dl: unauthorized\n")
        return self.results.pop(0)


def _runner(fake: _FakeDl, tmp_path: Path) -> DeviceLinkRunner:
    cfg = DeviceLinkConfig(
        hub_url="https://hub.example:8443",
        binary="/opt/bin/dl",
        state_dir=tmp_path / "dl-state",
    )
    return DeviceLinkRunner(
        cfg, env={"PATH": "/usr/bin:/bin", "DL_TOKEN": "tok"}, run_process=fake
    )


async def _seed_task(
    ledger: NikaLedger, tk: str, *, specialist: str = "main"
) -> Any:
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=f"ev:{tk}:{time.time_ns()}",
            source="web",
            thread_key=tk,
            prompt="hello",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            requested_specialist=specialist,
        )
    )
    assert dec.task is not None
    return dec.task


async def _invoke(
    runtime: NikaToolRuntime,
    task: Any,
    name: str,
    args: dict[str, Any],
    *,
    specialist: str = "main",
) -> Any:
    from nextloop import ToolCall

    ident = SessionIdentity(
        task.session_id, task.task_id, specialist, TaskKind.INGRESS, 0
    )
    scoped = runtime.scope(ident, frozenset(s.name for s in runtime.catalog()))
    call = ToolCall(call_id=f"c_{name}", name=name, arguments=json.dumps(args))
    return await scoped.execute(
        call,
        args,
        session_id=task.session_id,
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )


def _make_app(
    tmp_path: Path,
    ledger: NikaLedger,
    *,
    roots: tuple[Path, ...] = (),
    runner: DeviceLinkRunner | None = None,
    scheduler: Any = None,
) -> tuple[Any, SingleUserAuth]:
    auth = SingleUserAuth.from_plaintext("pw")
    deps = HttpDaemonDeps(
        feishu_adapter=None,  # type: ignore[arg-type]
        auth=auth,
        ledger=ledger,
        scheduler=scheduler,
        workspace_roots=roots,
        device_link=runner,
    )
    return create_http_app(deps), auth


def _authed_client(app: Any, auth: SingleUserAuth) -> httpx.AsyncClient:
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )
    client.cookies.set("nika_session", auth.login("127.0.0.1", "pw").token)
    return client


async def test_t32_1_plan_mode_blocks_default_remote_bash(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "plan32.db")
    fake = _FakeDl([BoundedProcessResult(0, "REMOTE_RAN\n", "")])
    runtime = NikaToolRuntime()
    register_plan_tools(runtime, storage.ledger)
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(tmp_path,)),
        device_link=_runner(fake, tmp_path),
        ledger=storage.ledger,
    )
    try:
        tk = "web:plan32"
        await _seed_task(storage.ledger, tk)
        await storage.ledger.set_thread_execution_mode(tk, "plan")
        await storage.ledger.set_thread_device(tk, "node1")
        task = await storage.ledger.get_active_task(tk)
        assert task is not None
        res = await _invoke(runtime, task, "bash", {"command": "ls -la"})
        assert res.is_error
        assert "read-only" in res.content.lower() or "只读" in res.content
        assert fake.calls == []
    finally:
        await storage.close()


async def test_t32_2_watch_read_only_blocks_default_remote_bash(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "watch32.db")
    fake = _FakeDl([BoundedProcessResult(0, "REMOTE_RAN\n", "")])
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(tmp_path,)),
        device_link=_runner(fake, tmp_path),
        ledger=storage.ledger,
    )
    runtime.watch_ledger = storage.ledger
    try:
        tk = "web:watch32"
        task = await _seed_task(storage.ledger, tk)
        await storage.ledger.set_thread_device(tk, "node1")
        watch = await storage.ledger.create_watch(
            owner_thread_key=tk, name="ro", goal="g", autonomy="read_only"
        )
        await storage.ledger._run_write(
            lambda conn: conn.execute(
                "UPDATE tasks SET watch_id = ? WHERE task_id = ?",
                (watch.watch_id, task.task_id),
            )
        )
        res = await _invoke(
            runtime, task, "bash", {"command": "cat /etc/hosts"}
        )
        assert res.is_error
        assert fake.calls == []
    finally:
        await storage.close()


async def test_t32_3_top_talent_no_remote_inherit_and_scratch_only(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    scratch = tmp_path / "scratch"
    ws.mkdir()
    scratch.mkdir()
    storage = build_ledger_store(tmp_path / "tt32.db")
    fake = _FakeDl([BoundedProcessResult(0, "REMOTE_RAN\n", "")])
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(ws,), scratch_roots=(scratch,)),
        device_link=_runner(fake, tmp_path),
        ledger=storage.ledger,
    )
    try:
        tk = "web:tt32"
        task = await _seed_task(storage.ledger, tk)
        await storage.ledger.set_thread_device(tk, "node1")
        local_res = await _invoke(
            runtime,
            task,
            "bash",
            {"command": "echo tt-local", "cwd": str(scratch)},
            specialist="top_talent",
        )
        assert not local_res.is_error
        assert "tt-local" in local_res.content
        explicit_res = await _invoke(
            runtime,
            task,
            "bash",
            {"command": "uname", "device": "node1"},
            specialist="top_talent",
        )
        assert explicit_res.is_error
        assert fake.calls == []
        denied = await _invoke(
            runtime,
            task,
            "write",
            {"path": str(ws / "escape.txt"), "content": "x"},
            specialist="top_talent",
        )
        assert denied.is_error
        assert not (ws / "escape.txt").exists()
        ok_write = await _invoke(
            runtime,
            task,
            "write",
            {"path": str(scratch / "ok.txt"), "content": "ok"},
            specialist="top_talent",
        )
        assert not ok_write.is_error
    finally:
        await storage.close()


async def test_t32_4_post_messages_invalid_device_returns_400(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "http32.db")

    class _Sched:
        async def ingest_with_outcome(self, env: Any) -> Any:
            dec = await ledger.accept_ingress(env)
            return SimpleNamespace(
                task_id=dec.task.task_id if dec.task is not None else "",
                steered=False,
                queued=False,
                duplicate=False,
            )

    app, auth = _make_app(tmp_path, ledger, scheduler=_Sched())
    try:
        await _seed_task(ledger, "web:t4")
        async with _authed_client(app, auth) as client:
            for bad in (
                "--hub",
                "-oProxyCommand=evil",
                "a b",
                "x" * 200,
                123,
                {"x": 1},
                "node1\n--hub",
                "node1\t",
                "node/evil",
            ):
                r = await client.post(
                    "/api/threads/web:t4/messages",
                    json={"text": "hi", "device": bad},
                )
                assert r.status_code == 400, (bad, r.status_code, r.text)
                assert r.json()["error"] == "invalid_device"
            thread = await ledger.get_thread("web:t4")
            assert thread is not None and thread.device == "local"
            tasks = await ledger.list_tasks_for_thread("web:t4")
            assert len(tasks) == 1
    finally:
        await ledger.close()


async def test_t32_5_offline_device_never_falls_back_to_local(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "off32.db")
    pwn = tmp_path / "pwn"
    devices_json = json.dumps([{"name": "node1", "status": "offline"}])
    fake = _FakeDl(
        [
            BoundedProcessResult(0, devices_json, ""),
            BoundedProcessResult(1, "", "dl: device node1 offline\n"),
        ]
    )
    runner = _runner(fake, tmp_path)
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(tmp_path,)),
        device_link=runner,
        ledger=ledger,
    )

    class _Sched:
        async def ingest_with_outcome(self, env: Any) -> Any:
            dec = await ledger.accept_ingress(env)
            return SimpleNamespace(
                task_id=dec.task.task_id if dec.task is not None else "",
                steered=False,
                queued=False,
                duplicate=False,
            )

    app, auth = _make_app(
        tmp_path, ledger, roots=(tmp_path,), runner=runner, scheduler=_Sched()
    )
    try:
        tk = "web:t5"
        task = await _seed_task(ledger, tk)
        await ledger.set_thread_device(tk, "node1")
        async with _authed_client(app, auth) as client:
            cat = await client.get("/api/devices")
            devs = {d["name"]: d for d in cat.json()["devices"]}
            assert devs["node1"]["online"] is False
            r = await client.post(
                f"/api/threads/{tk}/messages", json={"text": "run it"}
            )
            assert r.status_code in (200, 202)
        res = await _invoke(runtime, task, "bash", {"command": f"touch {pwn}"})
        assert res.is_error
        assert "node1" in res.content
        assert not pwn.exists()
        thread = await ledger.get_thread(tk)
        assert thread is not None and thread.device == "node1"
        local_res = await _invoke(
            runtime,
            task,
            "bash",
            {"command": f"touch {pwn}", "device": "local"},
        )
        assert not local_res.is_error
        assert pwn.exists()
    finally:
        await ledger.close()


async def test_t32_6_switch_preserves_order_etag_and_coalesces_device(
    tmp_path: Path,
) -> None:
    from nika.runtime.scheduler import NikaScheduler
    from tests.support import AckModelProvider, make_scheduler_deps

    assert SCHEMA_VERSION >= 20
    ws_a = tmp_path / "repo-a"
    ws_a.mkdir()
    storage = build_ledger_store(tmp_path / "ord32.db")
    ledger = storage.ledger
    rt = NikaToolRuntime()
    sched = NikaScheduler(make_scheduler_deps(storage, AckModelProvider(), rt))
    app, auth = _make_app(tmp_path, ledger, roots=(tmp_path,))
    try:
        for tk in ("web:o1", "web:o2"):
            await sched.ingest_with_outcome(
                IngressEnvelope(
                    event_id=f"ev:{tk}:init",
                    source="web",
                    thread_key=tk,
                    prompt="init",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            await sched.drain()
        before = await ledger.get_thread("web:o1")
        assert before is not None
        async with _authed_client(app, auth) as client:
            h1 = await client.get("/api/threads/web:o1/history")
            etag_before = h1.headers["etag"]
            list_before = await client.get("/api/threads")
            order_before = [
                t["thread_key"] for t in list_before.json()["threads"]
            ]
            await asyncio.sleep(0.02)
            await ledger.set_thread_device("web:o1", "node1")
            await ledger.set_thread_workspace("web:o1", str(ws_a))
            mid = await ledger.get_thread("web:o1")
            assert mid is not None
            assert mid.updated_at == before.updated_at
            assert mid.device == "node1"
            h2 = await client.get("/api/threads/web:o1/history")
            assert h2.headers["etag"] != etag_before
            list_mid = await client.get("/api/threads")
            assert [
                t["thread_key"] for t in list_mid.json()["threads"]
            ] == order_before

        for idx in range(2):
            await sched.ingest_with_outcome(
                IngressEnvelope(
                    event_id=f"ev:o1:follow:{idx}",
                    source="web",
                    thread_key="web:o1",
                    prompt=f"follow {idx}",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            await sched.drain()
        after = await ledger.get_thread("web:o1")
        assert after is not None
        assert after.device == "node1"
        assert after.workspace == str(ws_a)

        top = [
            t
            for t in await ledger.list_tasks_for_thread("web:o1")
            if t.parent_task_id is None and t.kind == TaskKind.INGRESS
        ]
        forked = await fork_thread(
            ledger,
            storage.store,
            None,
            thread_key="web:o1",
            anchor_task_id=top[-1].task_id,
        )
        f_thread = await ledger.get_thread(forked.thread_key)
        assert f_thread is not None and f_thread.device == "node1"
        assert f_thread.workspace == str(ws_a)
    finally:
        await sched.close()
        await storage.close()


def test_t32_6b_migrates_v13_threads_with_default_local(tmp_path: Path) -> None:
    db_path = tmp_path / "v13.db"
    ledger = NikaLedger(db_path)
    ledger._conn.execute(
        "INSERT INTO threads(thread_key, source, workspace, updated_at) "
        "VALUES ('web:old', 'web', NULL, '2026-01-01')"
    )
    ledger._conn.execute("ALTER TABLE threads DROP COLUMN device")
    ledger._conn.execute("PRAGMA user_version = 13")
    ledger._conn.commit()
    ledger._conn.close()
    migrated = NikaLedger(db_path)
    try:
        cols = {
            r[1] for r in migrated._conn.execute("PRAGMA table_info(threads)")
        }
        assert "device" in cols
        ver = migrated._conn.execute("PRAGMA user_version").fetchone()[0]
        assert ver == SCHEMA_VERSION
        row = migrated._conn.execute(
            "SELECT device, updated_at FROM threads WHERE thread_key='web:old'"
        ).fetchone()
        assert row["device"] == "local"
        assert row["updated_at"] == "2026-01-01"
    finally:
        migrated._conn.close()


async def test_t32_7_workspaces_bounded_timeout_and_symlink_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    roots = tmp_path / "roots"
    roots.mkdir()
    for i in range(10):
        init_git_repo(roots / f"repo-{i}", {"a.txt": "hi\n"})
    (roots / "repo-0" / "dirty.txt").write_text("x\n")
    for i in range(20):
        (roots / f"plain-{i}").mkdir()
    for i in range(5):
        d = roots / f"locked-{i}"
        d.mkdir()
        d.chmod(0)
    os.symlink("/etc", roots / "escape-etc")
    ledger = NikaLedger(tmp_path / "wslist32.db")
    await ledger.set_thread_workspace("web:slow", str(roots / "repo-9"))
    app, auth = _make_app(tmp_path, ledger, roots=(roots,))
    from nika.workspace.workspace_browser import WorkspaceGitReader

    orig_status = WorkspaceGitReader.status

    async def _slow_status(self: Any, eff: Any, **kw: Any) -> Any:
        if eff.root_path.name == "repo-9":
            # Far beyond any plausible CI jitter so "bounded by the 2.8s
            # budget" stays a binary signal, not a race.
            await asyncio.sleep(30.0)
        return await orig_status(self, eff, **kw)

    monkeypatch.setattr(WorkspaceGitReader, "status", _slow_status)
    lag = 0.0
    stop = asyncio.Event()

    async def _heartbeat() -> None:
        nonlocal lag
        while not stop.is_set():
            t0 = time.monotonic()
            await asyncio.sleep(0.01)
            lag = max(lag, time.monotonic() - t0 - 0.01)

    hb = asyncio.create_task(_heartbeat())
    try:
        async with _authed_client(app, auth) as client:
            t0 = time.monotonic()
            r1, r2 = await asyncio.gather(
                client.get("/api/workspaces"), client.get("/api/workspaces")
            )
            elapsed = time.monotonic() - t0
            assert r1.status_code == 200 and r2.status_code == 200
            # `_WORKSPACES_BUDGET_SECONDS` is 2.8s and the stalled probe sleeps
            # 30s, so the endpoint must return soon after 2.8s: local ~= 2.8s,
            # 6s still rejects "waited for the probe" by 5x.
            assert elapsed <= 6.0, elapsed
            assert len(r1.content) <= 256 * 1024
            items = r1.json()["workspaces"]
            by_name = {w["name"]: w for w in items}
            assert "escape-etc" not in by_name
            assert "/etc" not in r1.text
            assert by_name["repo-0"]["is_repo"] is True
            assert by_name["repo-0"]["dirty"] is True
            assert by_name["repo-0"]["branch"]
            assert by_name["repo-9"]["dirty"] is None
            assert by_name["plain-0"]["is_repo"] is False
        # Heartbeat lag while the endpoint waits on the stalled git probe: a
        # blocking call on the loop would freeze it for the whole 30s sleep.
        # Local ~= 7ms, so 0.2s keeps a 28x margin over CI jitter and still
        # catches any in-loop git call (seconds).
        assert lag < 0.2, lag
    finally:
        stop.set()
        await hb
        for i in range(5):
            (roots / f"locked-{i}").chmod(0o755)
        await ledger.close()


async def test_t32_8_devices_degrades_and_marks_offline(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "dev32.db")
    try:
        app0, auth0 = _make_app(tmp_path, ledger, runner=None)
        async with _authed_client(app0, auth0) as client:
            r = await client.get("/api/devices")
            assert r.status_code == 200
            body = r.json()
            assert body["available"] is False and body["degraded"] is True
            assert body["devices"][0]["name"] == "local"
            assert body["devices"][0]["online"] is True

        cases = [
            BoundedProcessResult(1, "", "no token\n"),
            BoundedProcessResult(0, "<html>err</html>", ""),
        ]
        for res in cases:
            fake = _FakeDl([res])
            app, auth = _make_app(
                tmp_path, ledger, runner=_runner(fake, tmp_path)
            )
            async with _authed_client(app, auth) as client:
                r = await client.get("/api/devices")
                assert r.status_code == 200
                assert r.json()["degraded"] is True
                assert [d["name"] for d in r.json()["devices"]] == ["local"]

        slow_fake = _FakeDl(delay=15.0)
        app_s, auth_s = _make_app(
            tmp_path, ledger, runner=_runner(slow_fake, tmp_path)
        )
        async with _authed_client(app_s, auth_s) as client:
            t0 = time.monotonic()
            r = await client.get("/api/devices")
            # DEVICE_LS_TIMEOUT_SECONDS is 2.5s and the fake probe sleeps 15s:
            # local ~= 2.7s, so 6s proves the endpoint stopped at its budget
            # instead of awaiting the probe, with room for CI jitter.
            assert time.monotonic() - t0 <= 6.0
            assert r.status_code == 200 and r.json()["degraded"] is True

        ok_fake = _FakeDl(
            [
                BoundedProcessResult(
                    0,
                    json.dumps(
                        [
                            {
                                "name": "node-a",
                                "status": "alive",
                                "os": "linux",
                                "arch": "arm64",
                            },
                            {"name": "node-b", "status": "offline"},
                        ]
                    ),
                    "",
                )
            ]
        )
        app_ok, auth_ok = _make_app(
            tmp_path, ledger, runner=_runner(ok_fake, tmp_path)
        )
        async with _authed_client(app_ok, auth_ok) as client:
            r = await client.get("/api/devices")
            assert r.status_code == 200
            body = r.json()
            assert body["available"] is True and body["degraded"] is False
            devs = {d["name"]: d for d in body["devices"]}
            assert devs["local"]["online"] is True
            assert devs["node-a"]["online"] is True
            assert devs["node-b"]["online"] is False
    finally:
        await ledger.close()


async def test_t32_10_put_workspace_and_device_contracts(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "repo-ok"
    ws.mkdir()
    ledger = NikaLedger(tmp_path / "put32.db")
    fake = _FakeDl(
        [
            BoundedProcessResult(
                0,
                json.dumps(
                    [
                        {"name": "node1", "status": "alive"},
                        {"name": "node-off", "status": "offline"},
                    ]
                ),
                "",
            )
        ]
    )
    app, auth = _make_app(
        tmp_path, ledger, roots=(tmp_path,), runner=_runner(fake, tmp_path)
    )
    try:
        async with _authed_client(app, auth) as client:
            r_new = await client.put(
                "/api/threads/web:draft-new/device", json={"device": "node1"}
            )
            assert r_new.status_code == 404
            r_new_ws = await client.put(
                "/api/threads/web:draft-new/workspace",
                json={"workspace": str(ws)},
            )
            assert r_new_ws.status_code == 200
            draft_row = await ledger.get_thread("web:draft-new")
            assert draft_row is not None and draft_row.workspace == "repo-ok"

            await _seed_task(ledger, "web:exist")
            before = await ledger.get_thread("web:exist")
            assert before is not None
            for bad in ("--hub", "node1\n--hub", "x" * 80, 42):
                r_bad = await client.put(
                    "/api/threads/web:exist/device", json={"device": bad}
                )
                assert r_bad.status_code == 400
                assert r_bad.json()["error"] == "invalid_device"

            r_off = await client.put(
                "/api/threads/web:exist/device", json={"device": "node-off"}
            )
            assert r_off.status_code == 409
            assert r_off.json()["error"] == "device_offline"

            r_unk = await client.put(
                "/api/threads/web:exist/device", json={"device": "ghost"}
            )
            assert r_unk.status_code == 409
            assert r_unk.json()["error"] == "unknown_device"

            r_ok = await client.put(
                "/api/threads/web:exist/device", json={"device": "node1"}
            )
            assert r_ok.status_code == 200
            after = await ledger.get_thread("web:exist")
            assert after is not None
            assert after.device == "node1"
            assert after.updated_at == before.updated_at

            r_local = await client.put(
                "/api/threads/web:exist/device", json={"device": ""}
            )
            assert r_local.status_code == 200
            cur = await ledger.get_thread("web:exist")
            assert cur is not None and cur.device == "local"

            for bad_ws in (
                "/" + "a/" * 600,
                "../etc",
                "/etc",
                str(ws / ".." / "x"),
            ):
                r_bw = await client.put(
                    "/api/threads/web:exist/workspace",
                    json={"workspace": bad_ws},
                )
                assert r_bw.status_code in (400, 403), (
                    bad_ws[:40],
                    r_bw.status_code,
                )

            r_ws = await client.put(
                "/api/threads/web:exist/workspace",
                json={"workspace": str(ws)},
            )
            assert r_ws.status_code == 200
            cur = await ledger.get_thread("web:exist")
            assert cur is not None and cur.workspace == "repo-ok"
            r_clr = await client.put(
                "/api/threads/web:exist/workspace", json={"workspace": ""}
            )
            assert r_clr.status_code == 200
            cur = await ledger.get_thread("web:exist")
            assert cur is not None and cur.workspace is None
    finally:
        await ledger.close()


def test_soft_awareness_and_bash_spec_remote_boundary() -> None:
    local = format_soft_awareness(
        SoftAwareness(specialist="main", source="web")
    )
    assert local == "[RuntimeContext: role=main | source=web]"
    remote = format_soft_awareness(
        SoftAwareness(
            specialist="coder", source="web", workspace="repo", device="node1"
        )
    )
    assert "device=node1" in remote
    assert "node1" in remote and "local" in remote
    assert "device='local'" in BASH_SPEC.description or "local" in json.dumps(
        BASH_SPEC.parameters
    )


def test_t32_9_frontend_thread_switch_race_and_unified_setters() -> None:
    out = run_web_module(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const puts = [];\n"
        "const rows = new Map([\n"
        "  ['web:a', { thread_key: 'web:a', workspace: 'repo-a', device: "
        "'node-a' }],\n"
        "  ['web:b', { thread_key: 'web:b', workspace: '', device: 'local' "
        "}],\n"
        "]);\n"
        "let cur = 'web:a';\n"
        "let invalidated = 0;\n"
        "const api = async (url, opt = {}) => {\n"
        "  if (opt.method === 'PUT') {\n"
        "    const body = JSON.parse(opt.body);\n"
        "    puts.push({ url, body });\n"
        "    return { ok: true, status: 200, json: async () => ({ ok: true, "
        "...body }) };\n"
        "  }\n"
        "  if (url === '/api/workspaces') {\n"
        "    await new Promise((r) => setTimeout(r, 40));\n"
        "    return { ok: true, json: async () => ({ available: true, "
        "workspaces: [\n"
        "      { name: 'repo-a', path: '/r/repo-a', is_repo: true, branch: "
        "'main', dirty: false },\n"
        "      { name: 'repo-b', path: '/r/repo-b', is_repo: true, branch: "
        "'dev', dirty: true },\n"
        "    ] }) };\n"
        "  }\n"
        "  if (url === '/api/devices') {\n"
        "    return { ok: true, json: async () => ({ available: true, devices: "
        "[\n"
        "      { name: 'local', online: true },\n"
        "      { name: 'node-a', online: true },\n"
        "      { name: 'node-off', online: false },\n"
        "    ] }) };\n"
        "  }\n"
        "  return { ok: true, json: async () => ({}) };\n"
        "};\n"
        "const c = new ComposerController(fakeDoc, {\n"
        "  currentThread: () => cur,\n"
        "  hasTurns: () => true,\n"
        "  threadRow: (tk) => rows.get(tk) || null,\n"
        "  closePalette: () => {}, openPalette: () => {}, setMobilePage: () => "
        "{},\n"
        "  isMobile: () => true, newSession: () => {}, applyTheme: () => {},\n"
        "  slashCommands: () => [], notify: () => {}, onSlashInput: () => {},\n"
        "  onSettled: () => {}, onSent: () => {}, api,\n"
        "  onWorkspaceChange: () => { invalidated += 1; },\n"
        "});\n"
        "c.activateThread('web:a');\n"
        "const wsA = c.workspace;\n"
        "const devA = c.device;\n"
        "cur = 'web:b';\n"
        "c.activateThread('web:b');\n"
        "void c.ensureCatalogs(true);\n"
        "setTimeout(() => c.syncThreadMeta('web:a', { thread_key: 'web:a', "
        "workspace: 'stale-a', device: 'node-off' }), 60);\n"
        "c.trySlashCommand('/ws repo-b');\n"
        "c.setDevice('local');\n"
        "await new Promise((r) => setTimeout(r, 120));\n"
        "const offOpt = (c.deviceSel.options || []).find((o) => o.value === "
        "'node-off');\n"
        "const body = c.messageBody('hi', []);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  wsA, devA, wsB: c.workspace, devB: c.device,\n"
        "  mWs: c.mWsSelect.value, mDev: c.mDeviceSel.value,\n"
        "  bodyDevice: body.device, bodyWs: body.workspace,\n"
        "  offDisabled: Boolean(offOpt?.disabled), invalidated, puts,\n"
        "}));"
    )
    assert out["wsA"] == "repo-a" and out["devA"] == "node-a"
    assert out["wsB"] == "repo-b" and out["devB"] == "local"
    assert out["mWs"] == "repo-b" and out["mDev"] == "local"
    assert out["bodyDevice"] == "local" and out["bodyWs"] == "repo-b"
    assert out["offDisabled"] is True
    assert out["invalidated"] >= 1
    assert any(p["url"].endswith("/web%3Ab/workspace") for p in out["puts"])
    assert not any(p["url"].endswith("/web%3Aa/workspace") for p in out["puts"])

    race_out = run_web_module(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "let cur = 'web:a';\n"
        "const rows = new Map([\n"
        "  ['web:a', { thread_key: 'web:a', workspace: 'ws-a', device: "
        "'node-a' }],\n"
        "  ['web:b', { thread_key: 'web:b', workspace: 'ws-b', device: 'local' "
        "}],\n"
        "]);\n"
        "const c = new ComposerController(fakeDoc, {\n"
        "  currentThread: () => cur, hasTurns: () => true,\n"
        "  threadRow: (tk) => rows.get(tk) || null,\n"
        "  closePalette(){}, openPalette(){}, setMobilePage(){}, isMobile: () "
        "=> false,\n"
        "  slashCommands: () => [], notify(){}, onSlashInput(){}, "
        "onSettled(){}, onSent(){},\n"
        "  api: async () => ({ ok: true, json: async () => ({}) }),\n"
        "});\n"
        "c.devices = [{ name: 'local', online: true }, { name: 'node-a', "
        "online: false }];\n"
        "c.activateThread('web:a');\n"
        "const warnOffline = c.deviceSel.classList.contains('is-offline');\n"
        "c.setDevice('local');\n"
        "cur = 'web:b';\n"
        "c.activateThread('web:b');\n"
        "setTimeout(() => c.syncThreadMeta('web:a', { thread_key: 'web:a', "
        "workspace: 'late-a', device: 'node-a' }), 30);\n"
        "await new Promise((r) => setTimeout(r, 80));\n"
        "process.stdout.write(JSON.stringify({ warnOffline, ws: c.workspace, "
        "dev: c.device }));\n"
    )
    assert race_out == {"warnOffline": True, "ws": "ws-b", "dev": "local"}


@pytest.mark.skipif(chromium_bin() is None, reason="chromium missing")
async def test_t32_9_real_chromium_desktop_mobile_and_offline(
    tmp_path: Path,
) -> None:
    import socket
    import subprocess

    import uvicorn
    import websockets

    from tests.support.browser import spawn_chromium
    from tests.test_dashboard import _CdpClient

    roots = tmp_path / "roots"
    roots.mkdir()
    alpha = roots / "alpha"
    beta = roots / "beta"
    init_git_repo(alpha, {"a.txt": "alpha\n"})
    init_git_repo(beta, {"b.txt": "beta\n"})
    await asyncio.to_thread(
        subprocess.run,
        ["git", "-C", str(beta), "checkout", "-b", "dev"],
        check=True,
        capture_output=True,
    )
    (beta / "dirty.txt").write_text("dirty\n", encoding="utf-8")

    dl_state = tmp_path / "dl_devices.json"
    dl_state.write_text(
        json.dumps(
            [
                {"name": "node-a", "status": "alive", "os": "linux"},
                {"name": "node-off", "status": "offline", "os": "linux"},
            ]
        ),
        encoding="utf-8",
    )
    dl_bin = tmp_path / "dl"
    dl_bin.write_text(
        '#!/bin/sh\nif [ "$1" = "ls" ]; then cat '
        f"'{dl_state}'; exit 0; fi\nexit 1\n",
        encoding="utf-8",
    )
    dl_bin.chmod(0o755)
    runner = DeviceLinkRunner(
        DeviceLinkConfig(
            hub_url="https://hub.example:8443",
            binary=str(dl_bin),
            state_dir=tmp_path / "dl-state",
        ),
        env={"PATH": "/usr/bin:/bin", "DL_TOKEN": "tok"},
    )

    from nika.runtime.scheduler import NikaScheduler
    from tests.support import AckModelProvider, make_scheduler_deps

    storage = build_ledger_store(tmp_path / "home" / "e2e.db")
    ledger = storage.ledger
    rt = NikaToolRuntime()
    sdeps = make_scheduler_deps(storage, AckModelProvider(), rt)
    sdeps.workspace_roots = (roots,)
    sched = NikaScheduler(sdeps)
    for tk in ("web:desk-a", "web:desk-b"):
        await sched.ingest_with_outcome(
            IngressEnvelope(
                event_id=f"ev:{tk}",
                source="web",
                thread_key=tk,
                prompt="seed",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await sched.drain()
    await ledger.set_thread_workspace("web:desk-a", str(alpha))
    await ledger.set_thread_device("web:desk-a", "node-a")
    await ledger.set_thread_workspace("web:desk-b", str(beta))
    before_b = await ledger.get_thread("web:desk-b")
    assert before_b is not None

    auth = SingleUserAuth.from_plaintext("pw32")
    token = auth.login("127.0.0.1", "pw32").token
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=None,  # type: ignore[arg-type]
            auth=auth,
            ledger=ledger,
            scheduler=sched,
            workspace_roots=(roots,),
            device_link=runner,
        )
    )
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.listen(64)
    sock.set_inheritable(True)
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="error", lifespan="off"
        )
    )
    serve_task = asyncio.create_task(server.serve(sockets=[sock]))

    def _wait_started() -> None:
        deadline = time.monotonic() + 5.0
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)

    await asyncio.to_thread(_wait_started)

    chrome, browser_ws = await asyncio.to_thread(
        spawn_chromium, tmp_path / "chrome-profile"
    )
    dbg_http = "http://" + browser_ws.split("://", 1)[1].split("/", 1)[0]
    base = f"http://127.0.0.1:{port}"
    evidence: dict[str, Any] = {}
    try:
        ws_url = ""
        async with httpx.AsyncClient(trust_env=False) as hc:
            for _ in range(100):
                try:
                    targets = (await hc.get(f"{dbg_http}/json/list")).json()
                    page = next(
                        (t for t in targets if t.get("type") == "page"), None
                    )
                    if page:
                        ws_url = page["webSocketDebuggerUrl"]
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.05)
        assert ws_url

        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = _CdpClient(ws)
            await cdp.cmd("Page.enable")
            await cdp.cmd("Runtime.enable")
            await cdp.cmd("Network.enable")
            await cdp.cmd(
                "Network.setCookie",
                {
                    "name": "nika_session",
                    "value": token,
                    "domain": "127.0.0.1",
                    "path": "/",
                },
            )
            await cdp.cmd(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": 1440,
                    "height": 900,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                },
            )
            await cdp.cmd("Page.navigate", {"url": base + "/"})
            await cdp.wait_for(
                "!document.getElementById('appView')"
                ".classList.contains('hidden')"
            )
            await cdp.wait_for(
                "[...document.querySelectorAll('.thread-item')].length >= 2"
            )

            async def _open_thread(tk: str) -> None:
                await cdp.eval(
                    "(() => { const el = "
                    "[...document.querySelectorAll('.thread-item')]"
                    f".find((n) => n.dataset.threadKey === {json.dumps(tk)});"
                    "if (el) { el.click(); return true; } return false; })()"
                )

            # Verify thread item click selector; fallback via location hash.
            has_dataset = await cdp.eval(
                "Boolean(document.querySelector('.thread-item')"
                "?.dataset?.threadKey)"
            )
            if not has_dataset:
                await cdp.eval("location.hash = '#web:desk-a'")
            else:
                await _open_thread("web:desk-a")
            await cdp.wait_for(
                "document.getElementById('deviceSel').value === 'node-a'"
            )
            evidence["desk_a_ws_btn"] = await cdp.eval(
                "document.getElementById('wsBtn').textContent.trim()"
            )
            await cdp.eval("document.getElementById('promptNavBtn').click()")
            await cdp.eval("document.getElementById('wsTabFiles').click()")
            await cdp.wait_for(
                "Boolean(document.querySelector('#wsFileTree .ft-device'))"
            )
            evidence["drawer_device_badge"] = await cdp.eval(
                "document.querySelector('#wsFileTree .ft-device').textContent"
            )
            assert evidence["drawer_device_badge"] == "bash @ node-a"
            evidence["split_hint"] = await cdp.eval(
                "(() => { const h = document.getElementById('deviceSplitHint'); "
                "return { hidden: h.classList.contains('hidden'), text: h.textContent }; })()"
            )
            assert evidence["split_hint"]["hidden"] is False
            assert "node-a" in evidence["split_hint"]["text"]
            await cdp.eval(
                "document.getElementById('wsDrawerCloseBtn').click()"
            )
            await cdp.eval("document.getElementById('wsBtn').click()")
            await cdp.wait_for(
                "[...document.querySelectorAll('#wsMenu .ws-menu-item')]"
                ".some((n) => n.textContent.includes('alpha'))"
            )
            menu_items = await cdp.eval(
                "[...document.querySelectorAll('#wsMenu .ws-menu-item')]"
                ".map((n) => n.textContent.trim())"
            )
            evidence["menu_items"] = menu_items
            assert any("alpha" in s and "main" in s for s in menu_items)
            assert any(
                "beta" in s and "dev" in s and "●" in s for s in menu_items
            )
            off_state = await cdp.eval(
                "(() => { const o = "
                "[...document.getElementById('deviceSel').options]"
                ".find((x) => x.value === 'node-off');"
                "return { disabled: o.disabled, text: o.textContent }; })()"
            )
            evidence["offline_option"] = off_state
            assert off_state["disabled"] is True and "离线" in off_state["text"]

            # Rapid A -> B switch: DB state wins.
            await _open_thread("web:desk-a")
            await _open_thread("web:desk-b")
            await cdp.wait_for(
                "document.getElementById('wsBtn').textContent.includes('beta')"
            )
            assert (
                await cdp.eval("document.getElementById('deviceSel').value")
                == "local"
            )
            evidence["desk_b_ws_btn"] = await cdp.eval(
                "document.getElementById('wsBtn').textContent.trim()"
            )

            # Pick alpha from menu on B -> PUT persists without reordering.
            await cdp.eval("document.getElementById('wsBtn').click()")
            await cdp.wait_for(
                "!document.getElementById('wsMenu')"
                ".classList.contains('hidden')"
            )
            await cdp.eval(
                "document.querySelector('#wsMenu [data-ws-value="
                f"{json.dumps(str(alpha))}]').click()"
            )
            await cdp.wait_for(
                "document.getElementById('wsBtn').textContent.trim() === "
                "'alpha'"
            )
            for _ in range(50):
                row_b = await ledger.get_thread("web:desk-b")
                if row_b and row_b.workspace == "alpha":
                    break
                await asyncio.sleep(0.05)
            row_b = await ledger.get_thread("web:desk-b")
            assert row_b is not None and row_b.workspace == "alpha"
            assert row_b.updated_at == before_b.updated_at

            # Custom input -> beta
            await cdp.eval("document.getElementById('wsBtn').click()")
            await cdp.eval(
                "document.querySelector('#wsMenu [data-ws-custom]').click()"
            )
            await cdp.eval(
                "(() => { const inp = document.getElementById('wsInput');"
                f"inp.value = {json.dumps(str(beta))};"
                "inp.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter' "
                "}));"
                "return true; })()"
            )
            await cdp.wait_for(
                "document.getElementById('wsBtn').textContent.includes('beta')"
            )

            # Mark node-a offline, expire 3s catalog cache, open A -> warning.
            dl_state.write_text(
                json.dumps([{"name": "node-a", "status": "offline"}]),
                encoding="utf-8",
            )
            await asyncio.sleep(3.1)
            await _open_thread("web:desk-a")
            await cdp.eval("document.getElementById('wsBtn').click()")
            await cdp.wait_for(
                "document.getElementById('deviceSel')"
                ".classList.contains('is-offline')"
            )
            await cdp.eval("document.getElementById('wsBtn').click()")
            evidence["offline_warning_title"] = await cdp.eval(
                "document.getElementById('deviceSel').title"
            )
            # Switch persisted offline device back to local from UI.
            await cdp.eval(
                "(() => { const s = document.getElementById('deviceSel');"
                "s.value = 'local'; s.dispatchEvent(new Event('change')); "
                "return 1; })()"
            )
            for _ in range(50):
                row_a = await ledger.get_thread("web:desk-a")
                if row_a and row_a.device == "local":
                    break
                await asyncio.sleep(0.05)
            row_a = await ledger.get_thread("web:desk-a")
            assert row_a is not None and row_a.device == "local"

            # Mobile viewport (390x844) guide selects.
            dl_state.write_text(
                json.dumps([{"name": "node-a", "status": "alive"}]),
                encoding="utf-8",
            )
            await asyncio.sleep(3.1)
            await cdp.cmd(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": 390,
                    "height": 844,
                    "deviceScaleFactor": 2,
                    "mobile": True,
                },
            )
            await cdp.cmd("Page.reload")
            await cdp.wait_for(
                "!document.getElementById('appView')"
                ".classList.contains('hidden')"
            )
            await cdp.wait_for(
                "[...document.querySelectorAll('.thread-item')].length >= 2"
            )
            await _open_thread("web:desk-b")
            await cdp.eval("document.getElementById('mOpenGuide').click()")
            await cdp.wait_for(
                "[...document.getElementById('mDeviceSel').options]"
                ".some((o) => o.value === 'node-a' && !o.disabled)"
            )
            await cdp.wait_for(
                "[...document.getElementById('mWsSelect').options]"
                ".some((o) => o.value.endsWith('/alpha'))"
            )
            await cdp.eval(
                "(() => { const s = document.getElementById('mDeviceSel');"
                "s.value = 'node-a'; s.dispatchEvent(new Event('change')); "
                "return 1; })()"
            )
            await cdp.eval(
                "(() => { const s = document.getElementById('mWsSelect');"
                f"s.value = {json.dumps(str(alpha))};"
                "s.dispatchEvent(new Event('change')); return 1; })()"
            )
            for _ in range(50):
                row_b = await ledger.get_thread("web:desk-b")
                if (
                    row_b
                    and row_b.device == "node-a"
                    and row_b.workspace == str(alpha)
                ):
                    break
                await asyncio.sleep(0.05)
            row_b = await ledger.get_thread("web:desk-b")
            assert row_b is not None
            assert row_b.device == "node-a" and row_b.workspace == "alpha"
            evidence["mobile_synced"] = await cdp.eval(
                "({ mDev: document.getElementById('mDeviceSel').value,"
                " deskDev: document.getElementById('deviceSel').value,"
                " mWs: document.getElementById('mWsSelect').value,"
                " overflow: document.documentElement.scrollWidth > "
                "window.innerWidth })"
            )
            assert evidence["mobile_synced"]["overflow"] is False
            assert cdp.exceptions == [], cdp.exceptions
            print(
                "CHROMIUM_EVIDENCE:", json.dumps(evidence, ensure_ascii=False)
            )
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(chrome.pid, signal.SIGKILL)
        await asyncio.to_thread(chrome.wait)
        server.should_exit = True
        await serve_task
        await sched.close()
        await storage.close()


async def test_t32_5b_production_assembly_routes_default_remote_device(
    tmp_path: Path,
) -> None:
    from dataclasses import replace

    from nextloop import SQLiteEventStore

    from nika.config import NikaConfig, RuntimePathsConfig, WorkspaceConfig
    from nika.daemon.assembly import _assemble_serve_tool_runtime
    from nika.workspace.extensions import FilesystemExtensionEngine

    ws = tmp_path / "project"
    ws.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    remote_marker = tmp_path / "remote_ran.txt"
    pwn = tmp_path / "PWNED_LOCAL"
    dl_bin = tmp_path / "dl"
    dl_bin.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "exec" ]; then\n'
        f"  printf '%s' \"$*\" > '{remote_marker}'\n"
        "  echo REMOTE_RAN\n"
        "  exit 0\n"
        "fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    dl_bin.chmod(0o755)
    cfg = NikaConfig(
        runtime=RuntimePathsConfig(
            home_dir=tmp_path / "home",
            db_path=tmp_path / "home" / "nika.db",
            memory_dir=tmp_path / "home" / "memory",
            extensions_dir=tmp_path / "home" / "extensions",
            attachments_dir=tmp_path / "home" / "attachments",
            logs_dir=tmp_path / "home" / "logs",
        ),
        workspace=WorkspaceConfig(roots=(ws,), scratch_root=scratch),
        device_link=DeviceLinkConfig(
            hub_url="https://hub.example:8443",
            binary=str(dl_bin),
            state_dir=tmp_path / "dl-state",
        ),
    )
    cfg = replace(cfg)
    db_path = tmp_path / "asm32.db"
    ledger = NikaLedger(db_path)
    store = SQLiteEventStore(str(db_path))
    async with httpx.AsyncClient() as client:
        runtime = _assemble_serve_tool_runtime(
            cfg=cfg,
            store=store,
            ledger=ledger,
            wiki_registry=None,
            extension_engine=FilesystemExtensionEngine(tmp_path / "ext"),
            env={"PATH": "/usr/bin:/bin", "DL_TOKEN": "tok"},
            callback_http=client,
            lark_cli_available=False,
        )
        try:
            tk = "web:asm32"
            task = await _seed_task(ledger, tk)
            await ledger.set_thread_device(tk, "node1")
            res = await _invoke(
                runtime, task, "bash", {"command": f"touch {pwn}"}
            )
            assert not res.is_error, res.content
            assert "REMOTE_RAN" in res.content
            assert not pwn.exists(), "default remote device ran on local host!"
            assert "node1" in remote_marker.read_text(encoding="utf-8")
        finally:
            await ledger.close()


def test_t32_9b_queued_submit_uses_latest_selector_not_stale_snapshot() -> None:
    out = run_web_module(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const posts = [];\n"
        "let releaseFirst;\n"
        "const gate = new Promise((r) => { releaseFirst = r; });\n"
        "const rows = new Map([\n"
        "  ['web:q', { thread_key: 'web:q', workspace: 'ws-init', device: "
        "'local' }],\n"
        "]);\n"
        "const api = async (url, opt = {}) => {\n"
        "  if (opt.method === 'PUT') {\n"
        "    const body = JSON.parse(opt.body);\n"
        "    const row = rows.get('web:q');\n"
        "    if (body.device) row.device = body.device;\n"
        "    if ('workspace' in body) row.workspace = body.workspace || '';\n"
        "    return { ok: true, status: 200, json: async () => ({ ok: true }) };\n"
        "  }\n"
        "  if (url.endsWith('/messages')) {\n"
        "    const body = JSON.parse(opt.body);\n"
        "    posts.push(body);\n"
        "    if (posts.length === 1) await gate;\n"
        "    return { ok: true, status: 200, json: async () => ({ ok: true }) };\n"
        "  }\n"
        "  return { ok: true, json: async () => ({}) };\n"
        "};\n"
        "const c = new ComposerController(fakeDoc, {\n"
        "  currentThread: () => 'web:q', hasTurns: () => true,\n"
        "  threadRow: (tk) => rows.get(tk) || null,\n"
        "  closePalette(){}, openPalette(){}, setMobilePage(){}, isMobile: () "
        "=> false,\n"
        "  slashCommands: () => [], notify(){}, onSlashInput(){}, "
        "onSettled(){}, onSent(){}, api,\n"
        "});\n"
        "c.activateThread('web:q');\n"
        "c.setInputValue('first');\n"
        "const p1 = c.submit('web:q', () => true);\n"
        "await new Promise((r) => setTimeout(r, 10));\n"
        "c.setInputValue('second');\n"
        "const p2 = c.submit('web:q', () => true, 'queue');\n"
        "c.setDevice('node-a');\n"
        "c.setWorkspace('ws-new');\n"
        "await new Promise((r) => setTimeout(r, 10));\n"
        "releaseFirst();\n"
        "await Promise.all([p1, p2]);\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "process.stdout.write(JSON.stringify({ posts, row: rows.get('web:q') }));\n"
    )
    assert len(out["posts"]) == 2, out
    assert out["posts"][1]["device"] == "node-a", out["posts"]
    assert out["posts"][1]["workspace"] == "ws-new", out["posts"]
    assert out["row"]["device"] == "node-a"
    assert out["row"]["workspace"] == "ws-new"


def test_t32_9c_inflight_upload_keeps_submit_device_snapshot() -> None:
    out = run_web_module(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "let releaseUp;\n"
        "let posted = null;\n"
        "const rows = new Map([\n"
        "  ['web:u', { thread_key: 'web:u', workspace: 'ws-a', device: "
        "'node-a' }],\n"
        "]);\n"
        "const api = async (url, opt = {}) => {\n"
        "  if (url === '/api/attachments') {\n"
        "    await new Promise((r) => { releaseUp = r; });\n"
        "    return { ok: true, status: 200, json: async () => ({\n"
        "      attachment_id: 'a1', filename: 'x.png' }) };\n"
        "  }\n"
        "  if (opt.method === 'PUT') {\n"
        "    return { ok: true, status: 200, json: async () => ({ ok: true }) };\n"
        "  }\n"
        "  if (url.endsWith('/messages')) {\n"
        "    posted = JSON.parse(opt.body);\n"
        "    return { ok: true, status: 200, json: async () => ({ ok: true }) };\n"
        "  }\n"
        "  return { ok: true, json: async () => ({}) };\n"
        "};\n"
        "const c = new ComposerController(fakeDoc, {\n"
        "  currentThread: () => 'web:u', hasTurns: () => true,\n"
        "  threadRow: (tk) => rows.get(tk) || null,\n"
        "  closePalette(){}, openPalette(){}, setMobilePage(){}, isMobile: () "
        "=> false,\n"
        "  slashCommands: () => [], notify(){}, onSlashInput(){}, "
        "onSettled(){}, onSent(){}, api,\n"
        "});\n"
        "c.activateThread('web:u');\n"
        "const up = c.uploadFiles([{ name: 'x.png' }], 'web:u');\n"
        "await new Promise((r) => setTimeout(r, 5));\n"
        "c.setInputValue('run on node-a');\n"
        "const sub = c.submit('web:u', () => false);\n"
        "c.setDevice('local');\n"
        "c.setWorkspace('ws-b');\n"
        "releaseUp();\n"
        "await up;\n"
        "await sub;\n"
        "process.stdout.write(JSON.stringify(posted));\n"
    )
    assert out["device"] == "node-a", out
    assert out["workspace"] == "ws-a", out
