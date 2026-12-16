"""PR #89 Round-1 review regression tests (Issue #32 workspace + Device Link)."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from nika.config import DeviceLinkConfig, NikaConfig, RuntimePathsConfig
from nika.contracts import (
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    SessionIdentity,
    TaskKind,
)
from nika.core.tools import NikaToolRuntime
from nika.daemon.assembly import _configured_device_link_runner
from nika.proc import BoundedProcessResult
from nika.storage.db import NikaLedger
from nika.web import http_workspace_api as ws_api_mod
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from nika.workspace.device_link import DeviceLinkRunner
from nika.workspace.workspace import WorkspaceMount, register_workspace_tools
from tests.support import STATIC_URI as _STATIC
from tests.support import build_ledger_store, run_web_module


class _FakeDl:
    def __init__(
        self,
        results: list[BoundedProcessResult] | None = None,
        *,
        exc: Exception | None = None,
    ) -> None:
        self.results = list(results or [])
        self.exc = exc
        self.calls: list[tuple[str, ...]] = []

    async def __call__(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        max_seconds: float,
        cancel: asyncio.Event | None = None,
        max_output_bytes: int = 1024,
    ) -> BoundedProcessResult:
        del env, cancel, max_output_bytes, max_seconds
        self.calls.append(tuple(argv))
        if self.exc is not None:
            raise self.exc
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


def _app(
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


def _authed(app: Any, auth: SingleUserAuth) -> httpx.AsyncClient:
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )
    client.cookies.set("nika_session", auth.login("127.0.0.1", "pw").token)
    return client


async def _seed(ledger: NikaLedger, tk: str) -> Any:
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=f"ev:{tk}:{time.time_ns()}",
            source="web",
            thread_key=tk,
            prompt="hello",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    assert dec.task is not None
    return dec.task


async def _bash(
    runtime: NikaToolRuntime, task: Any, args: dict[str, Any]
) -> Any:
    from nextloop import ToolCall

    ident = SessionIdentity(
        task.session_id, task.task_id, "main", TaskKind.INGRESS, 0
    )
    scoped = runtime.scope(ident, frozenset(s.name for s in runtime.catalog()))
    call = ToolCall(call_id="c_bash", name="bash", arguments=json.dumps(args))
    return await scoped.execute(
        call,
        args,
        session_id=task.session_id,
        turn=1,
        step=1,
        cancel=asyncio.Event(),
    )


async def test_r1_1_bash_defaults_cwd_to_thread_workspace_without_cwd(
    tmp_path: Path,
) -> None:
    roots = tmp_path / "repos"
    proj = roots / "proj"
    proj.mkdir(parents=True)
    (proj / "whereami.txt").write_text("IN_THREAD_WORKSPACE\n")
    storage = build_ledger_store(tmp_path / "ws32.db")
    runtime = NikaToolRuntime()
    # Assembly passes ledger directly to register_workspace_tools; plan/watch
    # ledgers may not be wired on the runtime when bash runs.
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(roots,), scratch_roots=(tmp_path / "scratch",)),
        ledger=storage.ledger,
    )
    try:
        task = await _seed(storage.ledger, "web:r1-ws")
        await storage.ledger.set_thread_workspace("web:r1-ws", "proj")
        res = await _bash(runtime, task, {"command": "cat whereami.txt && pwd"})
        assert not res.is_error, res.content
        assert "IN_THREAD_WORKSPACE" in res.content
        assert str(proj.resolve()) in res.content
    finally:
        await storage.close()


async def test_r1_2_history_etag_invalidates_on_workspace_device_and_creation(
    tmp_path: Path,
) -> None:
    roots = tmp_path / "repos"
    (roots / "alpha").mkdir(parents=True)
    (roots / "beta").mkdir(parents=True)
    ledger = NikaLedger(tmp_path / "etag32.db")
    fake = _FakeDl(
        [
            BoundedProcessResult(
                0, json.dumps([{"name": "node-a", "status": "alive"}]), ""
            )
        ]
    )
    app, auth = _app(
        tmp_path, ledger, roots=(roots,), runner=_runner(fake, tmp_path)
    )
    try:
        tk = "web:r1-etag"
        async with _authed(app, auth) as client:
            r0 = await client.get(f"/api/threads/{tk}/history")
            assert r0.status_code == 200
            assert r0.json()["thread_exists"] is False
            etag0 = r0.headers["etag"]

            # Binding a workspace on a draft thread creates the thread row and
            # sets workspace: conditional /history must not answer 304.
            r_put = await client.put(
                f"/api/threads/{tk}/workspace", json={"workspace": "alpha"}
            )
            assert r_put.status_code == 200
            r1 = await client.get(
                f"/api/threads/{tk}/history", headers={"If-None-Match": etag0}
            )
            assert r1.status_code == 200
            assert r1.json()["thread_exists"] is True
            assert r1.json()["workspace"] == "alpha"
            etag1 = r1.headers["etag"]
            assert etag1 != etag0

            r_put2 = await client.put(
                f"/api/threads/{tk}/workspace", json={"workspace": "beta"}
            )
            assert r_put2.status_code == 200
            r2 = await client.get(
                f"/api/threads/{tk}/history", headers={"If-None-Match": etag1}
            )
            assert r2.status_code == 200
            assert r2.json()["workspace"] == "beta"
            etag2 = r2.headers["etag"]
            assert etag2 != etag1

            r_dev = await client.put(
                f"/api/threads/{tk}/device", json={"device": "node-a"}
            )
            assert r_dev.status_code == 200
            r3 = await client.get(
                f"/api/threads/{tk}/history", headers={"If-None-Match": etag2}
            )
            assert r3.status_code == 200
            assert r3.json()["device"] == "node-a"
            assert r3.headers["etag"] != etag2
    finally:
        await ledger.close()


async def test_r1_3_api_devices_redacts_dl_stderr_and_exceptions(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "redact32.db")
    secret = "sk-" + "fake" + "x" * 32
    cases: list[_FakeDl] = [
        _FakeDl(
            [
                BoundedProcessResult(
                    1,
                    "",
                    f"dl ls failed: token={secret} "
                    "url=https://alice:hunter2@hub.example/x\n",
                )
            ]
        ),
        _FakeDl(exc=RuntimeError(f"dial failed token={secret}")),
    ]
    try:
        for fake in cases:
            app, auth = _app(tmp_path, ledger, runner=_runner(fake, tmp_path))
            async with _authed(app, auth) as client:
                r = await client.get("/api/devices")
                assert r.status_code == 200
                body = r.json()
                assert body["degraded"] is True
                err = body["error"]
                assert secret not in err
                assert "hunter2" not in err
                assert "[REDACTED]" in err
    finally:
        await ledger.close()


async def test_r1_4_remote_bash_output_is_tagged_and_ui_shows_split_hint(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "tag32.db")
    fake = _FakeDl(
        [
            BoundedProcessResult(0, "REMOTE_STDOUT_OK\n", ""),
            BoundedProcessResult(1, "", "dl: device node1 offline\n"),
        ]
    )
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(tmp_path,)),
        device_link=_runner(fake, tmp_path),
        ledger=storage.ledger,
    )
    expected_prefix = "[device=node1 · remote shell; file tools remain local]"
    try:
        await _seed(storage.ledger, "web:r1-tag")
        await storage.ledger.set_thread_device("web:r1-tag", "node1")
        task = (await storage.ledger.list_tasks_for_thread("web:r1-tag"))[0]
        ok = await _bash(runtime, task, {"command": "echo hi"})
        assert not ok.is_error
        assert expected_prefix in ok.content
        assert "REMOTE_STDOUT_OK" in ok.content

        err = await _bash(runtime, task, {"command": "echo hi"})
        assert err.is_error
        assert expected_prefix in err.content
    finally:
        await storage.close()

    out = run_web_module(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const c = new ComposerController(fakeDoc, { notify() {}, api: async () => ({ ok: true, status: 200, json: async () => ({}) }) });\n"
        "c.setWorkspace('proj-a');\n"
        "c.setDevice('node1');\n"
        "const hint = fakeDoc.getElementById('deviceSplitHint');\n"
        "const shown = Boolean(hint && !hint.classList.contains('hidden') && hint.textContent.includes('node1'));\n"
        "c.setDevice('local');\n"
        "const hiddenLocal = !hint || hint.classList.contains('hidden');\n"
        "c.setDevice('node1');\n"
        "c.setWorkspace('');\n"
        "const hiddenNoWs = !hint || hint.classList.contains('hidden');\n"
        "process.stdout.write(JSON.stringify({ shown, hiddenLocal, hiddenNoWs }));\n"
    )
    assert out["shown"] is True, out
    assert out["hiddenLocal"] is True, out
    assert out["hiddenNoWs"] is True, out


async def test_r1_5_offline_bound_device_allows_chat_and_fail_closes_bash(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "chat32.db")
    pwn = tmp_path / "pwn"
    fake = _FakeDl(
        [
            BoundedProcessResult(
                0, json.dumps([{"name": "node1", "status": "offline"}]), ""
            ),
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

    app, auth = _app(
        tmp_path, ledger, roots=(tmp_path,), runner=runner, scheduler=_Sched()
    )
    try:
        task = await _seed(ledger, "web:r1-chat")
        await ledger.set_thread_device("web:r1-chat", "node1")
        async with _authed(app, auth) as client:
            cat = await client.get("/api/devices")
            devs = {d["name"]: d for d in cat.json()["devices"]}
            assert devs["node1"]["online"] is False
            r = await client.post(
                "/api/threads/web:r1-chat/messages",
                json={"text": "explain this stack trace"},
            )
            assert r.status_code in (200, 202), r.text
        res = await _bash(runtime, task, {"command": f"touch {pwn}"})
        assert res.is_error
        assert not pwn.exists()
    finally:
        await ledger.close()


async def test_r1_6_workspaces_scan_bounded_by_single_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    roots = tmp_path / "many-repos"
    for i in range(80):
        d = roots / f"repo-{i:03d}"
        d.mkdir(parents=True)
    ledger = NikaLedger(tmp_path / "scan32.db")

    def _slow_git_info(eff: Any) -> dict[str, Any]:
        time.sleep(0.05)
        return {"is_repo": False, "branch": ""}

    monkeypatch.setattr(ws_api_mod, "lightweight_git_info", _slow_git_info)
    monkeypatch.setattr(ws_api_mod, "_WORKSPACES_CACHE_TTL_SECONDS", 0.0)
    app, auth = _app(tmp_path, ledger, roots=(roots,))
    try:
        async with _authed(app, auth) as client:
            t0 = time.monotonic()
            r = await client.get("/api/workspaces")
            elapsed = time.monotonic() - t0
            assert r.status_code == 200
            body = r.json()
            assert body["degraded"] is True
            # 80 serial 50ms probes = 4.0s unbounded; single 2.8s deadline must
            # stop the loop promptly.
            assert elapsed < 3.2, elapsed
    finally:
        await ledger.close()


async def test_r1_7a_local_bash_skips_device_lookup_without_device_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = build_ledger_store(tmp_path / "fast32.db")
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(tmp_path,)),
        device_link=None,
        ledger=storage.ledger,
    )
    try:
        task = await _seed(storage.ledger, "web:r1-fast")
        from nextloop import ToolContext

        from nika.workspace.workspace import _WorkspaceToolSet

        owner = _WorkspaceToolSet(
            runtime,
            WorkspaceMount(roots=(tmp_path,)),
            {},
            device_link=None,
            ledger=storage.ledger,
        )
        reads = 0
        orig_get_task = storage.ledger.get_task

        async def _counting_get_task(tid: str) -> Any:
            nonlocal reads
            reads += 1
            return await orig_get_task(tid)

        ident = SessionIdentity(
            task.session_id, task.task_id, "main", TaskKind.INGRESS, 0
        )
        runtime.scope(ident, frozenset())
        monkeypatch.setattr(storage.ledger, "get_task", _counting_get_task)
        ctx = ToolContext(
            session_id=task.session_id,
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        # Scheduler-pinned local turn: device resolution hits the in-memory
        # snapshot with zero ledger reads.
        runtime.bind_task_route(task.task_id, workspace=None, device="local")
        device, err = await owner._resolve_bash_device({}, ctx)
        assert err is None and device == "local"
        assert reads == 0, reads

        # Without a pinned snapshot, a thread bound to a remote device must
        # fail closed even when [device_link] is unconfigured (never local).
        runtime.clear_task_route(task.task_id)
        await storage.ledger.set_thread_device("web:r1-fast", "node1")
        device2, err2 = await owner._resolve_bash_device({}, ctx)
        assert err2 is not None and err2.is_error
        assert "node1" in err2.content
    finally:
        await storage.close()


async def test_r1_7b_configured_dl_missing_binary_fails_closed_on_bound_thread(
    tmp_path: Path,
) -> None:
    cfg = NikaConfig(
        runtime=RuntimePathsConfig(
            home_dir=tmp_path,
            db_path=tmp_path / "nika.db",
            memory_dir=tmp_path / "memory",
            extensions_dir=tmp_path / "extensions",
            attachments_dir=tmp_path / "attachments",
            logs_dir=tmp_path / "logs",
        )
    )
    cfg = replace(
        cfg,
        device_link=DeviceLinkConfig(
            hub_url="https://hub.example:8443",
            binary=str(tmp_path / "missing-dl-binary"),
            state_dir=tmp_path / "dl-state",
        ),
    )
    runner = _configured_device_link_runner(cfg, {})
    assert runner is not None, (
        "configured [device_link] must keep a runner so bound remote threads "
        "do not short-circuit to local when the dl binary is missing"
    )
    pwn = tmp_path / "pwn"
    storage = build_ledger_store(tmp_path / "nodl32.db")
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(tmp_path,)),
        device_link=runner,
        ledger=storage.ledger,
    )
    try:
        task = await _seed(storage.ledger, "web:r1-nodl")
        await storage.ledger.set_thread_device("web:r1-nodl", "node1")
        res = await _bash(runtime, task, {"command": f"touch {pwn}"})
        assert res.is_error
        assert not pwn.exists()
    finally:
        await storage.close()


async def test_r1_8_put_workspace_persists_canonical_normalized_path(
    tmp_path: Path,
) -> None:
    roots = tmp_path / "repos"
    target = roots / "real-repo"
    target.mkdir(parents=True)
    alias_candidate = roots / "alias-repo"
    alias: Path | None = alias_candidate
    try:
        await asyncio.to_thread(
            alias_candidate.symlink_to, target, target_is_directory=True
        )
    except OSError:
        alias = None
    ledger = NikaLedger(tmp_path / "norm32.db")
    app, auth = _app(tmp_path, ledger, roots=(roots,))
    try:
        await _seed(ledger, "web:r1-norm")
        async with _authed(app, auth) as client:
            raw = str(roots.resolve()) + "//real-repo/"
            r = await client.put(
                "/api/threads/web:r1-norm/workspace", json={"workspace": raw}
            )
            assert r.status_code == 200, r.text
            row = await ledger.get_thread("web:r1-norm")
            assert row is not None
            assert row.workspace == "real-repo"
            if alias is not None:
                r2 = await client.put(
                    "/api/threads/web:r1-norm/workspace",
                    json={"workspace": str(alias) + "/"},
                )
                assert r2.status_code == 200, r2.text
                row2 = await ledger.get_thread("web:r1-norm")
                assert row2 is not None
                assert row2.workspace == "real-repo"
    finally:
        await ledger.close()
