"""Lossless history compaction, bounded turn windowing, and lookup speed contracts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
from nika.core.tools import NikaToolRuntime
from nika.im.feishu import FeishuAdapter
from nika.runtime.events import OutputEventBus
from nika.runtime.sessions import register_session_tools
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import STATIC_URI as _STATIC
from tests.support import build_ledger_store
from tests.support import run_web_module as _run_node


class _NoopScheduler:
    pass


def _make_app(ledger: NikaLedger, bus: OutputEventBus) -> Any:
    return create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=_NoopScheduler(),  # type: ignore[arg-type]
                allowlist=frozenset({"ou_owner"}),
            ),
            auth=SingleUserAuth.from_plaintext("pw"),
            ledger=ledger,
            event_bus=bus,
        )
    )


async def _seed_busy_thread(
    ledger: NikaLedger, bus: OutputEventBus, *, turns: int, steps: int
) -> int:
    raw_count = 0
    for t in range(turns):
        dec = await ledger.accept_ingress(
            IngressEnvelope(
                event_id=f"ev_{t}",
                source="web",
                thread_key="web:perf",
                prompt=f"question {t}",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        tid = dec.task.task_id
        items: list[tuple[Any, dict[str, Any]]] = [
            ("task_started", {"kind": "ingress", "prompt": f"question {t}"}),
            (
                "state_sync",
                {"state": "switched", "specialist": "main", "source": "web"},
            ),
        ]
        for s in range(1, steps + 1):
            items.append(("step", {"step": s, "status": "running"}))
            items.append(
                (
                    "step",
                    {
                        "step": s,
                        "channel": "tool_call",
                        "index": 0,
                        "name": "ba",
                        "args_summary": "",
                    },
                )
            )
            items.append(
                (
                    "step",
                    {
                        "step": s,
                        "channel": "tool_call",
                        "index": 0,
                        "name": "bash",
                        "args_summary": "`ls`",
                    },
                )
            )
            items.append(
                (
                    "step",
                    {
                        "step": s,
                        "tools": [
                            {
                                "index": 0,
                                "name": "bash",
                                "args_summary": "`ls`",
                                "done": True,
                                "is_error": False,
                                "duration_ms": 12.0,
                            }
                        ],
                    },
                )
            )
        for _ in range(30):
            items.append(("text_delta", {"delta": "tok "}))
        items.append(("final", {"text": "tok " * 30}))
        await ledger.append_output_events_batch(
            thread_key="web:perf",
            task_id=tid,
            session_id="sess_main",
            specialist="main",
            items=items,
        )
        await ledger.settle_delivered(tid, f"fm_{t}", "done")
        raw_count += len(items)
    return raw_count


async def test_history_compacts_losslessly_and_windows_recent_turns(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "hist_perf.db")
    bus = OutputEventBus(ledger)
    try:
        raw_count = await _seed_busy_thread(ledger, bus, turns=50, steps=60)
        app = _make_app(ledger, bus)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            client.cookies.set(
                "nika_session",
                SingleUserAuth.from_plaintext("pw")
                .login("127.0.0.1", "pw")
                .token,
            )
            # Wait: use app's auth cookie from real login route
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])

            full = (
                await client.get(
                    "/api/threads/web:perf/history?turn_limit=0&compact=0"
                )
            ).json()
            win = (await client.get("/api/threads/web:perf/history")).json()

            assert win["total_turns"] == 50
            assert win["has_more_turns"] is True
            assert len(win["turns"]) == 40
            assert len(win["events"]) * 3 < raw_count

            full_tail = {
                **full,
                "turns": full["turns"][-40:],
                "events": [
                    e
                    for e in full["events"]
                    if e["task_id"] in {t["task_id"] for t in win["turns"]}
                ],
            }
            (tmp_path / "full_tail.json").write_text(json.dumps(full_tail))
            (tmp_path / "win.json").write_text(json.dumps(win))

        script = f"""
        import {{ readFileSync }} from 'node:fs';
        import {{ FeedView }} from '{_STATIC}turns.js';
        function render(path) {{
          const d = JSON.parse(readFileSync(path, 'utf8'));
          const feed = makeFeedView(FeedView);
          feed.applyHistory(d.turns, d.events);
          for (const v of feed.turns.values()) {{
            v.steps.list.classList.remove('hidden');
            v.steps.render();
          }}
          return feed.inner.innerHTML;
        }}
        const a = render('{tmp_path / "full_tail.json"}');
        const b = render('{tmp_path / "win.json"}');
        process.stdout.write(JSON.stringify({{ equal: a === b, len: a.length }}));
        """
        out = _run_node(script)
        assert out["len"] > 1000
        assert out["equal"] is True

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])
            oldest = win["turns"][0]["task_id"]
            older = (
                await client.get(
                    "/api/threads/web:perf/history?before_turn=" + oldest
                )
            ).json()
            assert len(older["turns"]) == 10
            assert older["has_more_turns"] is False
    finally:
        await ledger.close()


async def test_history_keeps_running_turn_and_older_active_tasks(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "running_perf.db")
    bus = OutputEventBus(ledger)
    try:
        await _seed_busy_thread(ledger, bus, turns=45, steps=2)
        dec_live = await ledger.accept_ingress(
            IngressEnvelope(
                event_id="ev_live",
                source="web",
                thread_key="web:perf",
                prompt="still running",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec_live.task is not None
        live_tid = dec_live.task.task_id
        await bus.emit(
            thread_key="web:perf",
            task_id=live_tid,
            session_id="sess_main",
            specialist="main",
            kind="task_started",
            payload={"kind": "ingress", "prompt": "still running"},
        )
        for i in range(20):
            await bus.emit(
                thread_key="web:perf",
                task_id=live_tid,
                session_id="sess_main",
                specialist="main",
                kind="text_delta",
                payload={"delta": f"p{i} "},
            )
        app = _make_app(ledger, bus)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])
            win = (await client.get("/api/threads/web:perf/history")).json()
            deltas = [
                e
                for e in win["events"]
                if e["task_id"] == live_tid and e["kind"] == "text_delta"
            ]
            assert len(deltas) == 1
            expected = "".join(f"p{i} " for i in range(20))
            assert deltas[0]["payload"]["delta"] == expected
    finally:
        await ledger.close()


async def test_session_ctl_recent_loads_only_requested_sessions(
    tmp_path: Path,
) -> None:
    bundle = build_ledger_store(tmp_path / "recent_perf.db")
    runtime = NikaToolRuntime()
    register_session_tools(runtime, bundle.store, bundle.ledger)
    counter = {"calls": 0}
    original = bundle.store.load_surface

    async def _counting_load(sid: str) -> Any:
        counter["calls"] += 1
        return await original(sid)

    bundle.store.load_surface = _counting_load  # type: ignore[assignment]
    try:
        from nextloop import EventType, NewEvent, SurfaceOp

        for i in range(25):
            dec = await bundle.ledger.accept_ingress(
                IngressEnvelope(
                    event_id=f"ev_r_{i}",
                    source="web",
                    thread_key=f"web:r_{i}",
                    prompt=f"q {i}",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            assert dec.task is not None
            sid = dec.task.session_id
            epoch, seq, _ = await bundle.store.attach_writer(sid, force=True)
            await bundle.store.append(
                sid,
                epoch,
                seq + 1,
                [
                    NewEvent(
                        EventType.USER_MESSAGE,
                        1,
                        0,
                        surface_op=SurfaceOp.APPEND,
                        payload={
                            "message": {"role": "user", "content": f"q {i}"}
                        },
                    )
                ],
            )
            await bundle.ledger.settle_delivered(dec.task.task_id, "fm", "ok")
        counter["calls"] = 0
        out = await runtime.invoke_direct(
            "session_ctl", {"action": "recent", "limit": 5}
        )
        assert "web:r_24" in out.content
        assert counter["calls"] <= 5
    finally:
        await bundle.store.close()
        await bundle.ledger.close()


async def test_terminal_task_compaction_cache_hits_and_invalidates_on_update(
    tmp_path: Path,
) -> None:
    from nika.contracts import TaskStatus
    from nika.runtime.history_view import HISTORY_CACHE

    HISTORY_CACHE.clear()
    ledger = NikaLedger(tmp_path / "cache_perf.db")
    bus = OutputEventBus(ledger)
    try:
        await _seed_busy_thread(ledger, bus, turns=6, steps=10)
        app = _make_app(ledger, bus)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])
            first = (await client.get("/api/threads/web:perf/history")).json()
            await ledger.drain_projection_tasks()
            orig_read = ledger._read_events_for_tasks_sync

            def _no_raw(*a: Any, **k: Any) -> Any:
                raise AssertionError("materialized terminal turns must not rescan raw events")

            ledger._read_events_for_tasks_sync = _no_raw  # type: ignore[method-assign]
            try:
                second = (await client.get("/api/threads/web:perf/history")).json()
            finally:
                ledger._read_events_for_tasks_sync = orig_read  # type: ignore[method-assign]
            assert first["events"] == second["events"]

            fresh = await ledger.accept_ingress(
                IngressEnvelope(
                    event_id="ev_cache_update",
                    source="web",
                    thread_key="web:perf",
                    prompt="cache update",
                    reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
                )
            )
            assert fresh.task is not None
            tid = fresh.task.task_id
            assert await ledger.mark_task_running(tid)
            await bus.emit(
                thread_key="web:perf",
                task_id=tid,
                session_id=fresh.task.session_id,
                specialist="main",
                kind="step",
                payload={"step": 99, "status": "running"},
            )
            await ledger.set_task_status(tid, TaskStatus.DONE)
            third = (await client.get("/api/threads/web:perf/history")).json()
            assert any(
                e["task_id"] == tid and e["payload"].get("step") == 99
                for e in third["events"]
            )
    finally:
        HISTORY_CACHE.clear()
        await ledger.close()


async def test_history_etag_returns_304_when_unchanged_and_200_after_new_event(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "etag_perf.db")
    bus = OutputEventBus(ledger)
    try:
        await _seed_busy_thread(ledger, bus, turns=3, steps=3)
        app = _make_app(ledger, bus)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])
            r1 = await client.get("/api/threads/web:perf/history")
            etag = r1.headers.get("etag")
            assert etag
            assert "private" in r1.headers.get("cache-control", "")

            r2 = await client.get(
                "/api/threads/web:perf/history",
                headers={"If-None-Match": etag},
            )
            assert r2.status_code == 304
            assert len(r2.content) == 0

            tasks = await ledger.list_tasks_for_thread("web:perf")
            last = tasks[-1]
            await bus.emit(
                thread_key="web:perf",
                task_id=last.task_id,
                session_id=last.session_id,
                specialist="main",
                kind="step",
                payload={"step": 99, "status": "running"},
            )
            r3 = await client.get(
                "/api/threads/web:perf/history",
                headers={"If-None-Match": etag},
            )
            assert r3.status_code == 200
            assert r3.headers.get("etag") != etag
    finally:
        await ledger.close()


async def test_history_etag_busts_when_db_epoch_changes(tmp_path: Path) -> None:
    """Daemon restarts change the DB epoch even when thread rows/seqs are
    unchanged; /history must not answer 304 with a stale-epoch cached body."""
    ledger = NikaLedger(tmp_path / "etag_epoch.db")
    bus = OutputEventBus(ledger)
    try:
        await _seed_busy_thread(ledger, bus, turns=2, steps=1)
        app = _make_app(ledger, bus)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])
            r1 = await client.get("/api/threads/web:perf/history")
            etag1 = r1.headers.get("etag")
            epoch1 = r1.json()["epoch"]
            assert etag1

            same = await client.get(
                "/api/threads/web:perf/history",
                headers={"If-None-Match": etag1},
            )
            assert same.status_code == 304

            # Simulate daemon restart / DB swap rotating the epoch only.
            ledger._epoch = "restarted-epoch-token"
            r2 = await client.get(
                "/api/threads/web:perf/history",
                headers={"If-None-Match": etag1},
            )
            assert r2.status_code == 200
            assert r2.headers.get("etag") != etag1
            assert r2.json()["epoch"] == "restarted-epoch-token"
            assert r2.json()["epoch"] != epoch1
    finally:
        await ledger.close()


async def test_history_compaction_preserves_thread_level_switch_events(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "hist_switch.db")
    bus = OutputEventBus(ledger)
    try:
        await _seed_busy_thread(ledger, bus, turns=2, steps=2)
        await bus.emit(
            thread_key="web:perf",
            task_id="",
            session_id="",
            specialist="coder",
            kind="state_sync",
            payload={
                "state": "switched",
                "specialist": "coder",
                "source": "web",
            },
        )
        app = _make_app(ledger, bus)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])
            body = (
                await client.get("/api/threads/web:perf/history?turn_limit=1")
            ).json()
            switched = [
                e
                for e in body["events"]
                if e["kind"] == "state_sync"
                and e["payload"].get("state") == "switched"
            ]
            assert switched[-1]["specialist"] == "coder"
            assert switched[-1]["task_id"] == ""
            assert switched[-1]["session_id"] == ""

            oldest = body["turns"][0]["task_id"]
            earlier = (
                await client.get(
                    f"/api/threads/web:perf/history?before_turn={oldest}"
                )
            ).json()
            assert all(e["task_id"] for e in earlier["events"])
    finally:
        await ledger.close()
