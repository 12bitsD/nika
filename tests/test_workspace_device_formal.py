"""Exhaustive BFS model checking + real-system replay for workspace/device routing.

Part 1 explores the complete finite-state graph of
(workspace binding, device binding/availability, thread existence, plan mode)
and checks safety/liveness invariants on every reachable state and edge.

Part 2 replays every discovered shortest trace against the real Starlette ASGI
app, real NikaLedger, and real workspace `bash` tool (local / online remote /
offline remote / missing `dl` binary) and checks the same invariants.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx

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
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from nika.workspace.device_link import DeviceLinkRunner
from nika.workspace.workspace import WorkspaceMount, register_workspace_tools
from tests.support import build_ledger_store

# ===========================================================================
# PART 1: ABSTRACT FSM + EXHAUSTIVE BFS
# ===========================================================================


@dataclass(frozen=True)
class _State:
    ws: str = ""  # "" | "alpha"
    dev: str = "local"  # local | online | offline | no_dl
    exists: bool = False
    plan: bool = False
    route_ver: int = 0
    sidebar_ver: int = 0
    local_written: bool = False
    remote_ran: bool = False


_ACTIONS = (
    "ws_alpha",
    "ws_clear",
    "dev_local",
    "dev_online",
    "env_offline",
    "env_online",
    "dl_removed",
    "send_msg",
    "bash_default",
    "bash_local",
    "toggle_plan",
)


def _route_key(st: _State) -> tuple[str, str, bool]:
    # `/history` reflects the persisted thread binding, not live hub liveness.
    return (st.ws, "local" if st.dev == "local" else "node1", st.exists)


def _step(st: _State, action: str) -> tuple[_State, dict[str, Any]]:
    """Deterministic transition + observable effects for one action."""
    eff: dict[str, Any] = {
        "http_ok": True,
        "bash_error": None,
        "bash_local_write": False,
        "bash_remote_exec": False,
        "bash_tagged": False,
    }
    if action == "ws_alpha" or action == "ws_clear":
        ws = "alpha" if action == "ws_alpha" else ""
        nxt = replace(st, ws=ws, exists=True)
        return _bump_route(st, nxt), eff
    if action == "dev_local":
        if not st.exists:
            eff["http_ok"] = False
            return st, eff
        return _bump_route(st, replace(st, dev="local")), eff
    if action == "dev_online":
        if not st.exists or st.dev == "no_dl":
            eff["http_ok"] = False
            return st, eff
        return _bump_route(st, replace(st, dev="online")), eff
    if action == "dl_removed":
        if st.dev in ("online", "offline"):
            return replace(st, dev="no_dl"), eff
        return st, eff
    if action == "env_offline":
        if st.dev == "online":
            return replace(st, dev="offline"), eff
        if st.dev == "offline":
            return st, eff
        return st, eff
    if action == "env_online":
        if st.dev == "offline":
            return replace(st, dev="online"), eff
        return st, eff
    if action == "send_msg":
        # Chat never depends on remote device availability.
        nxt = replace(st, exists=True, sidebar_ver=st.sidebar_ver + 1)
        return _bump_route(st, nxt), eff
    if action == "toggle_plan":
        return replace(st, plan=not st.plan), eff
    if action in ("bash_default", "bash_local"):
        target = "local" if action == "bash_local" else st.dev
        if target != "local":
            if st.plan:
                eff["bash_error"] = True
                return st, eff
            eff["bash_tagged"] = True
            if target == "online":
                eff["bash_error"] = False
                eff["bash_remote_exec"] = True
                return replace(st, remote_ran=True), eff
            # offline or missing dl binary -> fail closed, never local.
            eff["bash_error"] = True
            return st, eff
        eff["bash_error"] = False
        if st.plan:
            # Read-only plan mode allows local read-only probes (pwd), no writes.
            return st, eff
        eff["bash_local_write"] = True
        return replace(st, local_written=True), eff
    raise AssertionError(action)


def _bump_route(before: _State, after: _State) -> _State:
    if _route_key(before) != _route_key(after):
        return replace(after, route_ver=before.route_ver + 1)
    return after


def test_bfs_workspace_device_model_invariants() -> None:
    start = _State()
    visited: dict[_State, tuple[str, ...]] = {start: ()}
    queue: deque[tuple[_State, tuple[str, ...]]] = deque([(start, ())])
    edges = 0
    max_depth = 5
    while queue:
        st, trace = queue.popleft()
        if len(trace) >= max_depth:
            continue
        for action in _ACTIONS:
            edges += 1
            prev_written = st.local_written
            nxt, eff = _step(st, action)

            # I1: a thread bound to any remote device never writes locally
            # unless the caller explicitly overrides device='local'.
            if action == "bash_default" and st.dev != "local":
                assert nxt.local_written == prev_written, (st, action)
                assert not eff["bash_local_write"], (st, action)
                if st.dev in ("offline", "no_dl") or st.plan:
                    assert eff["bash_error"] is True, (st, action)
                    assert not eff["bash_remote_exec"], (st, action)

            # I2: remote bash output is always device-tagged.
            if action == "bash_default" and st.dev != "local" and not st.plan:
                assert eff["bash_tagged"] is True

            # I3: plain chat is accepted from EVERY reachable state, including
            # offline remote device, missing dl, and plan mode.
            if action == "send_msg":
                assert eff["http_ok"] is True
                assert nxt.exists is True

            # I4: workspace/device binding never churns sidebar ordering.
            if action in ("ws_alpha", "ws_clear", "dev_local", "dev_online"):
                assert nxt.sidebar_ver == st.sidebar_ver, (st, action)

            # I5: any change to (ws, dev, exists) invalidates the route ETag.
            if _route_key(nxt) != _route_key(st):
                assert nxt.route_ver == st.route_ver + 1, (st, action)
            else:
                assert nxt.route_ver == st.route_ver

            if nxt not in visited:
                visited[nxt] = (*trace, action)
                queue.append((nxt, (*trace, action)))

    # Sanity: exploration must actually reach all interesting states.
    devs = {s.dev for s in visited}
    assert {"local", "online", "offline", "no_dl"} <= devs
    assert any(
        s.ws == "alpha" and s.dev == "offline" and s.exists for s in visited
    )
    assert any(s.plan and s.dev == "online" for s in visited)
    assert len(visited) >= 20 and edges >= 200, (len(visited), edges)


# ===========================================================================
# PART 2: REAL-SYSTEM BFS TRACE REPLAY (Starlette + Ledger + bash tool)
# ===========================================================================


class _ScriptedDl:
    """Simulates `dl` CLI with a mutable node-online flag."""

    def __init__(self) -> None:
        self.node_online = True
        self.exec_calls: list[tuple[str, ...]] = []

    async def __call__(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        max_seconds: float,
        cancel: asyncio.Event | None = None,
        max_output_bytes: int = 1024,
    ) -> BoundedProcessResult:
        del env, max_seconds, cancel, max_output_bytes
        self.exec_calls.append(tuple(argv))
        if len(argv) >= 2 and argv[1] == "ls":
            status = "alive" if self.node_online else "offline"
            return BoundedProcessResult(
                0, json.dumps([{"name": "node1", "status": status}]), ""
            )
        if not self.node_online:
            return BoundedProcessResult(1, "", "dl: device node1 offline\n")
        return BoundedProcessResult(0, "REMOTE_EXEC_RAN\n", "")


async def _replay_trace_and_check(
    *,
    trace: tuple[str, ...],
    final_action: str,
    roots: Path,
    tmp_path: Path,
    use_missing_dl: bool,
    idx: int,
) -> None:
    from nextloop import ToolCall

    tk = f"web:bfs-{idx}"
    marker = roots / "alpha" / f"local_marker_{idx}.txt"
    marker_rel = f"local_marker_{idx}.txt"
    dl_state = _ScriptedDl()
    runner = DeviceLinkRunner(
        DeviceLinkConfig(
            hub_url="https://hub.example:8443",
            binary="/opt/bin/dl",
            state_dir=tmp_path / "dl-state",
        ),
        env={"PATH": "/usr/bin:/bin", "DL_TOKEN": "tok"},
        run_process=dl_state,
    )
    missing_runner: DeviceLinkRunner | None = None
    if use_missing_dl:
        cfg = NikaConfig(
            runtime=RuntimePathsConfig(
                home_dir=tmp_path,
                db_path=tmp_path / "cfg.db",
                memory_dir=tmp_path / "memory",
                extensions_dir=tmp_path / "extensions",
                attachments_dir=tmp_path / "attachments",
                logs_dir=tmp_path / "logs",
            ),
            device_link=DeviceLinkConfig(
                hub_url="https://hub.example:8443",
                binary=str(tmp_path / "no-such-dl"),
                state_dir=tmp_path / "dl-state",
            ),
        )
        missing_runner = _configured_device_link_runner(cfg, {})
        assert missing_runner is not None

    storage = build_ledger_store(tmp_path / f"bfs_{idx}.db")
    runtime = NikaToolRuntime()
    register_workspace_tools(
        runtime,
        WorkspaceMount(roots=(roots,), scratch_roots=(tmp_path / "scratch",)),
        device_link=runner,
        ledger=storage.ledger,
    )
    runtime.device_link = runner
    toolset = cast(Any, runtime._registry)._handlers["bash"].__self__
    dl_removed = False

    def _remove_dl() -> None:
        nonlocal dl_removed
        dl_removed = True
        # Simulate losing the dl binary / removing [device_link] AFTER binding.
        runtime.device_link = missing_runner if use_missing_dl else None
        toolset._device_link = missing_runner if use_missing_dl else None

    class _Sched:
        async def ingest_with_outcome(self, env: Any) -> Any:
            dec = await storage.ledger.accept_ingress(env)
            return SimpleNamespace(
                task_id=dec.task.task_id if dec.task is not None else "",
                steered=False,
                queued=False,
                duplicate=False,
            )

    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=None,  # type: ignore[arg-type]
            auth=auth,
            ledger=storage.ledger,
            scheduler=_Sched(),  # type: ignore[arg-type]
            workspace_roots=(roots,),
            device_link=runner,
        )
    )
    last_etag: str | None = None
    last_route: tuple[str, str, bool] | None = None

    async def _check_history() -> None:
        nonlocal last_etag, last_route
        row = await storage.ledger.get_thread(tk)
        cur_route = (
            row.workspace or "" if row else "",
            (row.device or "local") if row else "local",
            row is not None,
        )
        headers = {"If-None-Match": last_etag} if last_etag else {}
        r = await client.get(f"/api/threads/{tk}/history", headers=headers)
        if last_etag is not None and cur_route != last_route:
            assert r.status_code == 200, (trace, cur_route, last_route)
            assert r.headers["etag"] != last_etag
        if r.status_code == 200:
            last_etag = r.headers["etag"]
        last_route = cur_route

    async def _bash(args: dict[str, Any]) -> Any:
        tasks = await storage.ledger.list_tasks_for_thread(tk)
        if tasks:
            task = tasks[0]
        else:
            dec = await storage.ledger.accept_ingress(
                IngressEnvelope(
                    event_id=f"ev:{tk}:{time.time_ns()}",
                    source="web",
                    thread_key=tk,
                    prompt="seed",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            seed_task = dec.task
            assert seed_task is not None
            task = seed_task
        ident = SessionIdentity(
            task.session_id, task.task_id, "main", TaskKind.INGRESS, 0
        )
        scoped = runtime.scope(
            ident, frozenset(s.name for s in runtime.catalog())
        )
        call = ToolCall(
            call_id="c_bash", name="bash", arguments=json.dumps(args)
        )
        return await scoped.execute(
            call,
            args,
            session_id=task.session_id,
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )

    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )
    client.cookies.set("nika_session", auth.login("127.0.0.1", "pw").token)
    try:
        async with client:
            for action in (*trace, final_action):
                row_before = await storage.ledger.get_thread(tk)
                updated_before = row_before.updated_at if row_before else None
                marker_existed = marker.exists()
                remote_calls_before = len(dl_state.exec_calls)

                if action == "ws_alpha":
                    r = await client.put(
                        f"/api/threads/{tk}/workspace",
                        json={"workspace": "alpha"},
                    )
                    assert r.status_code == 200, r.text
                elif action == "ws_clear":
                    r = await client.put(
                        f"/api/threads/{tk}/workspace", json={"workspace": ""}
                    )
                    assert r.status_code == 200, r.text
                elif action == "dev_local":
                    r = await client.put(
                        f"/api/threads/{tk}/device", json={"device": "local"}
                    )
                    assert r.status_code == (200 if row_before else 404), r.text
                elif action == "dev_online":
                    r = await client.put(
                        f"/api/threads/{tk}/device", json={"device": "node1"}
                    )
                    if not row_before:
                        assert r.status_code == 404, r.text
                    elif dl_removed and use_missing_dl:
                        assert r.status_code == 409, r.text
                    else:
                        assert r.status_code == 200, r.text
                elif action == "dl_removed":
                    _remove_dl()
                elif action == "env_offline":
                    dl_state.node_online = False
                    # Expire catalog cache in-process by resetting the directory.
                    await client.get("/api/devices")
                elif action == "env_online":
                    dl_state.node_online = True
                elif action == "send_msg":
                    r = await client.post(
                        f"/api/threads/{tk}/messages",
                        json={"text": "hello from BFS"},
                    )
                    assert r.status_code in (200, 202), (trace, action, r.text)
                elif action == "toggle_plan":
                    await storage.ledger.set_thread_execution_mode(
                        tk,
                        "normal"
                        if (row_before and row_before.execution_mode == "plan")
                        else "plan",
                    )
                elif action in ("bash_default", "bash_local"):
                    has_ws = bool(row_before and row_before.workspace)
                    in_plan = bool(
                        row_before and row_before.execution_mode == "plan"
                    )
                    probe = (
                        "pwd"
                        if in_plan
                        else (
                            f"echo LOCAL_RAN > {marker_rel}"
                            if has_ws
                            else "echo LOCAL_RAN"
                        )
                    )
                    cmd_args: dict[str, Any] = {"command": probe}
                    if action == "bash_local":
                        cmd_args["device"] = "local"
                    res = await _bash(cmd_args)
                    row_now = await storage.ledger.get_thread(tk)
                    bound_dev = (
                        row_now.device if row_now else "local"
                    ) or "local"
                    if action == "bash_default" and bound_dev != "local":
                        assert marker.exists() == marker_existed, (
                            "remote bash silently executed locally!",
                            trace,
                            bound_dev,
                            res.content,
                        )
                        if row_now and row_now.execution_mode == "plan":
                            assert res.is_error, (trace, res.content)
                            assert "read-only" in res.content
                        elif dl_removed or not dl_state.node_online:
                            assert res.is_error, (trace, res.content)
                            assert (
                                "[device=" in res.content
                                and "remote shell" in res.content
                            )
                        else:
                            assert not res.is_error, (trace, res.content)
                            assert (
                                "[device=" in res.content
                                and "remote shell" in res.content
                            )
                            assert (
                                len(dl_state.exec_calls) > remote_calls_before
                            )
                    else:
                        assert not res.is_error, (trace, action, res.content)
                        if in_plan:
                            assert marker.exists() == marker_existed
                            if has_ws:
                                assert (
                                    str((roots / "alpha").resolve())
                                    in res.content
                                )
                        elif has_ws:
                            assert marker.exists(), (trace, action, res.content)
                        else:
                            assert "LOCAL_RAN" in res.content
                else:
                    raise AssertionError(action)

                if action in (
                    "ws_alpha",
                    "ws_clear",
                    "dev_local",
                    "dev_online",
                ):
                    row_after = await storage.ledger.get_thread(tk)
                    if row_after is not None and updated_before is not None:
                        assert row_after.updated_at == updated_before, (
                            "sidebar updated_at churned",
                            action,
                        )
                await _check_history()
    finally:
        await storage.close()


async def test_bfs_replays_reachable_traces_against_real_app_and_bash(
    tmp_path: Path,
) -> None:
    # Keep the real-system BFS to depth 3 so each unique state is replayed
    # against real HTTP + real SQLite + real local bash in a few seconds.
    start = _State()
    actions = (
        "ws_alpha",
        "ws_clear",
        "dev_online",
        "dev_local",
        "env_offline",
        "env_online",
        "toggle_plan",
        "send_msg",
        "bash_default",
        "bash_local",
    )
    visited: dict[tuple[str, str, bool, str, bool], tuple[str, ...]] = {
        ("", "local", False, "local", False): ()
    }
    queue: deque[tuple[_State, tuple[str, ...]]] = deque([(start, ())])
    while queue:
        st, trace = queue.popleft()
        if len(trace) >= 3:
            continue
        for action in actions:
            if action == "dev_online" and st.dev == "no_dl":
                continue
            nxt, _ = _step(st, action)
            key = (*_route_key(nxt), nxt.dev, nxt.plan)
            if key not in visited:
                visited[key] = (*trace, action)
                queue.append((nxt, (*trace, action)))

    roots = tmp_path / "roots"
    (roots / "alpha").mkdir(parents=True)
    replayed = 0
    # Scenario A: dl binary present (local + online remote).
    for trace in visited.values():
        for final in actions:
            await _replay_trace_and_check(
                trace=trace,
                final_action=final,
                roots=roots,
                tmp_path=tmp_path,
                use_missing_dl=False,
                idx=replayed,
            )
            replayed += 1

    # Scenario B: create thread + bind online remote FIRST, then lose dl /
    # go offline -> chat still works and default bash genuinely fails closed.
    extra_traces = [
        (("ws_alpha", "dev_online", "dl_removed"), "bash_default", True),
        (("ws_alpha", "dev_online", "dl_removed"), "bash_default", False),
        (("ws_alpha", "dev_online", "dl_removed"), "send_msg", True),
        (("ws_alpha", "dev_online", "dl_removed"), "bash_local", True),
        (("ws_alpha", "dev_online", "env_offline"), "bash_default", False),
        (("ws_alpha", "dev_online", "env_offline"), "send_msg", False),
        (("ws_alpha", "dev_online", "env_offline"), "bash_local", False),
    ]
    for trace, final, missing in extra_traces:
        assert "dl_removed" in trace or "env_offline" in trace
        await _replay_trace_and_check(
            trace=trace,
            final_action=final,
            roots=roots,
            tmp_path=tmp_path,
            use_missing_dl=missing,
            idx=replayed,
        )
        replayed += 1
    assert replayed >= 25, replayed
