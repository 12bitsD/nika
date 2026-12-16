"""PR #89 Round-2 regressions: fail-closed device lookup, per-turn route snapshots, contracts."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
from nextloop import (
    CandidateRequest,
    FinishReason,
    ModelResponse,
    SQLiteEventStore,
    ToolCall,
)

from nika.config import DeviceLinkConfig
from nika.contracts import (
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
    SessionIdentity,
    TaskKind,
)
from nika.core.tools import NikaToolRuntime
from nika.proc import BoundedProcessResult
from nika.runtime.scheduler import NikaScheduler
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import SCHEMA_VERSION
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from nika.workspace.device_link import DeviceLinkRunner
from nika.workspace.workspace import WorkspaceMount, register_workspace_tools
from tests.support import build_ledger_store, make_scheduler_deps


class _FakeDl:
    def __init__(self, results: list[BoundedProcessResult]) -> None:
        self.results = list(results)
        self.calls: list[tuple[str, ...]] = []

    async def __call__(
        self,
        argv: Any,
        *,
        env: Any,
        max_seconds: float,
        cancel: Any = None,
        max_output_bytes: int = 1024,
    ) -> BoundedProcessResult:
        del env, max_seconds, cancel, max_output_bytes
        self.calls.append(tuple(argv))
        if not self.results:
            return BoundedProcessResult(1, "", "dl: unauthorized\n")
        return self.results.pop(0)


def _runner(fake: _FakeDl, tmp_path: Path) -> DeviceLinkRunner:
    return DeviceLinkRunner(
        DeviceLinkConfig(
            hub_url="https://hub.example:8443",
            binary="/opt/bin/dl",
            state_dir=tmp_path / "dl-state",
        ),
        env={"PATH": "/usr/bin:/bin", "DL_TOKEN": "tok"},
        run_process=fake,
    )


def _app(
    ledger: NikaLedger,
    *,
    roots: tuple[Path, ...] = (),
    runner: DeviceLinkRunner | None = None,
    scheduler: Any = None,
) -> tuple[Any, SingleUserAuth]:
    auth = SingleUserAuth.from_plaintext("pw")
    return create_http_app(
        HttpDaemonDeps(
            feishu_adapter=None,  # type: ignore[arg-type]
            auth=auth,
            ledger=ledger,
            scheduler=scheduler,
            workspace_roots=roots,
            device_link=runner,
        )
    ), auth


def _client(app: Any, auth: SingleUserAuth) -> httpx.AsyncClient:
    c = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )
    c.cookies.set("nika_session", auth.login("127.0.0.1", "pw").token)
    return c


async def _seed(ledger: NikaLedger, tk: str) -> Any:
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=f"ev:{tk}:{time.time_ns()}",
            source="web",
            thread_key=tk,
            prompt="hi",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    assert dec.task is not None
    return dec.task


async def _tool(
    runtime: NikaToolRuntime, task: Any, name: str, args: dict[str, Any]
) -> Any:
    ident = SessionIdentity(
        task.session_id, task.task_id, "main", TaskKind.INGRESS, 0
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


async def test_r2_1_unconfigured_device_link_with_remote_bound_thread_fails_closed(
    tmp_path: Path,
) -> None:
    roots = tmp_path / "repos"
    roots.mkdir()
    pwn = roots / "pwn"
    storage = build_ledger_store(tmp_path / "nodl.db")
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(roots,)),
        device_link=None,
        ledger=storage.ledger,
    )

    class _Sched:
        async def ingest_with_outcome(self, env: Any) -> Any:
            dec = await storage.ledger.accept_ingress(env)
            return SimpleNamespace(
                task_id=dec.task.task_id if dec.task else "",
                steered=False,
                queued=False,
                duplicate=False,
            )

    app, auth = _app(
        storage.ledger, roots=(roots,), runner=None, scheduler=_Sched()
    )
    try:
        tk = "web:r2-nodl"
        first = await _seed(storage.ledger, tk)
        from nika.contracts import TaskStatus

        await storage.ledger.set_task_status(first.task_id, TaskStatus.DONE)
        async with _client(app, auth) as client:
            r = await client.post(
                f"/api/threads/{tk}/messages",
                json={"text": "check status", "device": "node1"},
            )
            assert r.status_code in (200, 202)
        row = await storage.ledger.get_thread(tk)
        assert row is not None and row.device == "node1"
        tasks = await storage.ledger.list_tasks_for_thread(tk)
        res = await _tool(
            runtime, tasks[-1], "bash", {"command": f"touch {pwn}"}
        )
        assert res.is_error, res.content
        assert "node1" in res.content
        assert not pwn.exists(), (
            "remote-bound thread silently ran bash locally!"
        )
    finally:
        await storage.close()


async def test_r2_2_inflight_turn_snapshot_isolated_from_midturn_switch_and_queue(
    tmp_path: Path,
) -> None:
    roots = tmp_path / "repos"
    for name in ("repo-a", "repo-b", "repo-c"):
        (roots / name).mkdir(parents=True)
    db_path = tmp_path / "snap.db"
    storage = build_ledger_store(db_path)
    store = SQLiteEventStore(str(db_path))
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(roots,), scratch_roots=(tmp_path / "scratch",)),
        ledger=storage.ledger,
    )

    t1_started = asyncio.Event()
    allow_t1_tool = asyncio.Event()
    t2_started = asyncio.Event()

    class _GatedProvider:
        def __init__(self) -> None:
            self.calls = 0
            self.pwd_outputs: list[str] = []

        async def complete(
            self,
            request: CandidateRequest,
            *,
            attempt: int,
            cancel: asyncio.Event,
        ) -> ModelResponse:
            del attempt, cancel
            self.calls += 1
            for m in request.messages:
                if m.role == "tool" and "/repos/repo-" in str(m.content or ""):
                    self.pwd_outputs.append(str(m.content))
            prompt = str(request.messages[-1].content or "")
            if "FIRST" in prompt and self.calls == 1:
                t1_started.set()
                return ModelResponse(
                    content="",
                    finish_reason=FinishReason.TOOL_CALLS,
                    tool_calls=(
                        ToolCall(
                            call_id="c1",
                            name="bash",
                            arguments=json.dumps({"command": "pwd"}),
                        ),
                    ),
                )
            if self.calls == 2:
                # Pause after the first bash so we can also run a second tool
                # in the same turn after switching workspace/queueing.
                await allow_t1_tool.wait()
                return ModelResponse(
                    content="",
                    finish_reason=FinishReason.TOOL_CALLS,
                    tool_calls=(
                        ToolCall(
                            call_id="c2",
                            name="bash",
                            arguments=json.dumps({"command": "pwd"}),
                        ),
                    ),
                )
            if "SECOND" in prompt and "pwd" not in prompt and self.calls >= 4:
                t2_started.set()
                return ModelResponse(
                    content="",
                    finish_reason=FinishReason.TOOL_CALLS,
                    tool_calls=(
                        ToolCall(
                            call_id="c3",
                            name="bash",
                            arguments=json.dumps({"command": "pwd"}),
                        ),
                    ),
                )
            return ModelResponse(
                content="done", finish_reason=FinishReason.STOP
            )

    provider = _GatedProvider()
    sdeps = make_scheduler_deps(storage, provider, runtime)
    sched = NikaScheduler(sdeps)
    app, auth = _app(storage.ledger, roots=(roots,), scheduler=sched)
    tk = "web:r2-snap"
    try:
        await storage.ledger.set_thread_workspace(tk, "repo-a")
        await storage.ledger.set_thread_device(tk, "local")
        async with _client(app, auth) as client:
            await client.post(
                f"/api/threads/{tk}/messages",
                json={
                    "text": "FIRST",
                    "workspace": "repo-a",
                    "device": "local",
                },
            )
            await asyncio.wait_for(t1_started.wait(), timeout=5.0)
            await asyncio.sleep(0.2)

            # User switches dropdown to repo-b AND queues a message targeting repo-c.
            r_ws = await client.put(
                f"/api/threads/{tk}/workspace", json={"workspace": "repo-b"}
            )
            assert r_ws.status_code == 200
            r_q = await client.post(
                f"/api/threads/{tk}/messages",
                json={
                    "text": "SECOND",
                    "send_mode": "queue",
                    "workspace": "repo-c",
                    "device": "local",
                },
            )
            assert r_q.status_code in (200, 202)
            mid = await storage.ledger.get_thread(tk)
            assert mid is not None
            assert mid.workspace != "repo-c", (
                "queued message overwrote running thread's workspace at enqueue time"
            )

            allow_t1_tool.set()
            await asyncio.wait_for(t2_started.wait(), timeout=5.0)
            await sched.drain()

        a_marker = (roots / "repo-a").resolve()
        c_marker = (roots / "repo-c").resolve()
        assert a_marker.is_dir() and c_marker.is_dir()
        after = await storage.ledger.get_thread(tk)
        assert after is not None
        assert after.workspace == "repo-c", (
            f"queued task did not adopt its workspace on start: {after.workspace}"
        )
        joined_pwds = "\n".join(provider.pwd_outputs)
        assert str((roots / "repo-a").resolve()) in joined_pwds, joined_pwds
        assert str((roots / "repo-c").resolve()) in joined_pwds, joined_pwds
        assert str((roots / "repo-b").resolve()) not in joined_pwds, (
            "in-flight turn's bash was hijacked by mid-turn workspace switch!",
            joined_pwds,
        )
    finally:
        await sched.close()
        await storage.close()
        store.close()


async def test_r2_4_put_workspace_accepts_null_and_empty_to_clear(
    tmp_path: Path,
) -> None:
    roots = tmp_path / "repos"
    (roots / "alpha").mkdir(parents=True)
    ledger = NikaLedger(tmp_path / "clear.db")
    app, auth = _app(ledger, roots=(roots,))
    try:
        tk = "web:r2-clear"
        await _seed(ledger, tk)
        async with _client(app, auth) as client:
            r1 = await client.put(
                f"/api/threads/{tk}/workspace", json={"workspace": "alpha"}
            )
            assert r1.status_code == 200
            r_null = await client.put(
                f"/api/threads/{tk}/workspace", json={"workspace": None}
            )
            assert r_null.status_code == 200, r_null.text
            row = await ledger.get_thread(tk)
            assert row is not None and not row.workspace
    finally:
        await ledger.close()


async def test_r2_5_remote_errors_redacted_and_bad_timeouts_return_tool_error(
    tmp_path: Path,
) -> None:
    big_stdout = "OK_LINE\n" * 1000
    fake = _FakeDl(
        [
            BoundedProcessResult(
                1, "", "dial https://alice:hunter2@hub.example/x failed"
            ),
            BoundedProcessResult(0, big_stdout, ""),
        ]
    )
    storage = build_ledger_store(tmp_path / "redact.db")
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(tmp_path,)),
        device_link=_runner(fake, tmp_path),
        ledger=storage.ledger,
    )
    try:
        task = await _seed(storage.ledger, "web:r2-redact")
        err = await _tool(
            runtime,
            task,
            "bash",
            {"command": "echo hi", "device": "node1"},
        )
        assert err.is_error
        assert "hunter2" not in err.content
        assert "[REDACTED]" in err.content

        ok = await _tool(
            runtime,
            task,
            "bash",
            {"command": "cat big", "device": "node1"},
        )
        assert not ok.is_error
        assert ok.content.count("OK_LINE") == 1000

        for bad_timeout in (float("nan"), 0, -3, 99999, "abc"):
            res = await _tool(
                runtime,
                task,
                "bash",
                {
                    "command": "echo hi",
                    "device": "node1",
                    "timeout_seconds": bad_timeout,
                },
            )
            assert res.is_error, (bad_timeout, res)
    finally:
        await storage.close()


def test_r2_6_v18_and_v19_databases_migrate_to_v20_with_device_column(
    tmp_path: Path,
) -> None:
    for ver in (18, 19):
        path = tmp_path / f"v{ver}.db"
        ledger = NikaLedger(path)
        ledger._conn.execute(
            "UPDATE threads SET workspace = 'old-ws' WHERE 1=0"
        )
        ledger._conn.execute("ALTER TABLE threads DROP COLUMN device")
        ledger._conn.execute(f"PRAGMA user_version = {ver}")
        ledger._conn.commit()
        ledger._conn.close()

        migrated = NikaLedger(path)
        try:
            cur_ver = migrated._conn.execute("PRAGMA user_version").fetchone()[
                0
            ]
            assert cur_ver == SCHEMA_VERSION == 20
            cols = {
                r[1]
                for r in migrated._conn.execute("PRAGMA table_info(threads)")
            }
            assert "device" in cols
        finally:
            migrated._conn.close()
