"""PR #116 Round-3 regressions: manual run_now episode markers + usage caching."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

from nika.contracts import TaskStatus
from nika.im.feishu import FeishuAdapter
from nika.storage.db import NikaLedger
from nika.watch import watches as watches_mod
from nika.watch.watches import WatchRunner
from nika.web import http_dashboard as dash_mod
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app


class _Sched:
    def __init__(self, ledger: NikaLedger) -> None:
        self.ledger = ledger
        self.launched: list[str] = []
        self._deps = SimpleNamespace(store=None, event_bus=None)

    async def launch_watch_task(self, task: Any) -> None:
        self.launched.append(task.task_id)
        await self.ledger.set_task_status(task.task_id, TaskStatus.RUNNING)

    async def stop(self, thread_key: str) -> bool:
        cancelled = await self.ledger.cancel_open_card_tasks_detailed(
            thread_key, stop_reason="user_stop"
        )
        return bool(cancelled)


async def _seed_paused_watch(
    ledger: NikaLedger, *, fails: int = 0
) -> tuple[WatchRunner, str]:
    w = await ledger.create_watch(
        owner_thread_key="web:owner",
        name="w",
        goal="g",
        wake_spec={"interval_sec": 300},
    )
    if fails:
        await ledger.update_watch_state(
            w.watch_id, "sleeping", consecutive_failures=fails
        )
    runner = WatchRunner(ledger, _Sched(ledger))  # type: ignore[arg-type]
    await runner.control_watch(w.watch_id, "pause")
    return runner, w.watch_id


async def test_paused_run_now_need_decision_approve_settle_stays_paused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _facts(watch: Any, env: Any = None) -> dict[str, Any]:
        del watch, env
        return {"exit_code": 0, "count": 1}

    monkeypatch.setattr(watches_mod, "collect_watch_facts", _facts)
    ledger = NikaLedger(tmp_path / "ep1.db")
    try:
        runner, wid = await _seed_paused_watch(ledger, fails=2)
        tk = f"watch:{wid}"
        await runner.control_watch(wid, "run_now")
        w = await ledger.get_watch(wid)
        assert w is not None and w.lease_task_id
        t1 = await ledger.get_task(w.lease_task_id)
        assert t1 is not None and t1.status == TaskStatus.RUNNING

        # T1 asks for human approval.
        await ledger.set_task_status(t1.task_id, TaskStatus.NEED_DECISION)
        await runner.reconcile_watches()
        w = await ledger.get_watch(wid)
        assert w is not None and w.state == "need_decision"

        # User approves -> continuation task T3 + notify_human_decision.
        res, t3, dup = await ledger.decide_approval_task(
            thread_key=tk,
            approval_task_id=t1.task_id,
            latch_event_id="ev:latch:1",
            action="decide",
            decision="approve",
            source="web",
            caller_event_id="ev:caller:1",
            prompt="approved",
        )
        assert res.get("ok") and t3 is not None and not dup, res
        await runner.notify_human_decision(tk, t3.task_id)
        w = await ledger.get_watch(wid)
        assert w is not None
        assert w.lease_task_id == t3.task_id and w.state == "active"

        await ledger.set_task_status(t3.task_id, TaskStatus.RUNNING)
        await ledger.set_task_status(t3.task_id, TaskStatus.DONE)
        await runner.reconcile_watches()

        settled = await ledger.get_watch(wid)
        assert settled is not None
        assert settled.state == "paused", settled.state
        assert settled.next_check_at is None
        assert not settled.lease_task_id
        # One-off manual run must not wipe the paused watch's prior failure count.
        assert settled.consecutive_failures == 2
    finally:
        await ledger.close()


async def test_paused_run_now_reconcile_handoff_to_continuation_keeps_paused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _facts(watch: Any, env: Any = None) -> dict[str, Any]:
        del watch, env
        return {"exit_code": 0, "count": 1}

    monkeypatch.setattr(watches_mod, "collect_watch_facts", _facts)
    ledger = NikaLedger(tmp_path / "ep2.db")
    try:
        runner, wid = await _seed_paused_watch(ledger)
        tk = f"watch:{wid}"
        await runner.control_watch(wid, "run_now")
        w = await ledger.get_watch(wid)
        assert w is not None and w.lease_task_id
        t1 = await ledger.get_task(w.lease_task_id)
        assert t1 is not None
        await ledger.set_task_status(t1.task_id, TaskStatus.NEED_DECISION)
        await runner.reconcile_watches()
        res, t3, _ = await ledger.decide_approval_task(
            thread_key=tk,
            approval_task_id=t1.task_id,
            latch_event_id="ev:latch:2",
            action="decide",
            decision="approve",
            source="web",
            prompt="approved",
        )
        assert res.get("ok") and t3 is not None
        # No notify_human_decision: reconcile_watches adopts the newer open task.
        await ledger.set_task_status(t3.task_id, TaskStatus.RUNNING)
        await runner.reconcile_watches()
        w = await ledger.get_watch(wid)
        assert w is not None and w.lease_task_id == t3.task_id
        await ledger.set_task_status(t3.task_id, TaskStatus.DONE)
        await runner.reconcile_watches()
        settled = await ledger.get_watch(wid)
        assert settled is not None
        assert settled.state == "paused", settled.state
        assert settled.next_check_at is None
    finally:
        await ledger.close()


async def test_resume_during_manual_run_now_is_not_rolled_back_on_settle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _facts(watch: Any, env: Any = None) -> dict[str, Any]:
        del watch, env
        return {"exit_code": 0, "count": 1}

    monkeypatch.setattr(watches_mod, "collect_watch_facts", _facts)
    ledger = NikaLedger(tmp_path / "resume.db")
    try:
        runner, wid = await _seed_paused_watch(ledger)
        await runner.control_watch(wid, "run_now")
        w = await ledger.get_watch(wid)
        assert w is not None and w.state == "active" and w.lease_task_id
        t1_id = w.lease_task_id
        assert (w.last_receipt or {}).get("_manual_prev_state") == "paused"

        # Explicit resume while the manual run is active: keep it running after.
        await runner.control_watch(wid, "resume")
        w_mid = await ledger.get_watch(wid)
        assert w_mid is not None
        assert not (w_mid.last_receipt or {}).get("_manual_prev_state")

        await ledger.set_task_status(t1_id, TaskStatus.DONE)
        await runner.reconcile_watches()
        settled = await ledger.get_watch(wid)
        assert settled is not None
        assert settled.state == "sleeping", settled.state
        assert settled.next_check_at is not None
    finally:
        await ledger.close()


def _make_app(ledger: NikaLedger, tmp_path: Path) -> Any:
    auth = SingleUserAuth.from_plaintext("pw")
    return create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=cast(Any, SimpleNamespace()),
                allowlist=frozenset(),
            ),
            auth=auth,
            ledger=ledger,
            memory_dir=tmp_path / "memory",
        )
    )


async def test_dashboard_usage_tasks_and_trace_use_offloop_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = NikaLedger(tmp_path / "dash.db")
    offloop_calls: list[str] = []
    fast_calls: list[str] = []
    orig_offloop = ledger.read_usage_offloop
    orig_fast = ledger._read_fast

    async def _spy_offloop(fn: Any) -> Any:
        offloop_calls.append("offloop")
        return await orig_offloop(fn)

    async def _spy_fast(fn: Any) -> Any:
        fast_calls.append("fast")
        return await orig_fast(fn)

    monkeypatch.setattr(ledger, "read_usage_offloop", _spy_offloop)
    monkeypatch.setattr(ledger, "_read_fast", _spy_fast)
    app = _make_app(ledger, tmp_path)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            r1 = await client.get("/api/dashboard/usage/tasks?limit=5")
            r2 = await client.get(
                "/api/dashboard/usage/trace?thread_key=web:x&limit=5"
            )
            assert r1.status_code == 200 and r2.status_code == 200
        assert len(offloop_calls) == 2, (offloop_calls, fast_calls)
        assert fast_calls == [], fast_calls
    finally:
        await ledger.close()


async def test_dashboard_usage_cache_key_tracks_default_local_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = NikaLedger(tmp_path / "midnight.db")
    dash_mod._USAGE_CACHE.clear()
    clock = {"now": datetime(2026, 5, 6, 23, 59, 0, tzinfo=UTC)}

    class _FakeDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            cur = clock["now"]
            return cur.astimezone(tz) if tz is not None else cur

    monkeypatch.setattr(dash_mod, "datetime", _FakeDatetime)
    app = _make_app(ledger, tmp_path)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.post("/auth/login", json={"password": "pw"})
            r1 = await client.get("/api/dashboard/usage?tz_offset_min=0")
            assert r1.status_code == 200
            assert r1.json()["filters"]["end"] == "2026-05-06"
            clock["now"] = datetime(2026, 5, 7, 0, 1, 0, tzinfo=UTC)
            r2 = await client.get("/api/dashboard/usage?tz_offset_min=0")
            assert r2.status_code == 200
            assert r2.json()["filters"]["end"] == "2026-05-07", r2.json()[
                "filters"
            ]
    finally:
        dash_mod._USAGE_CACHE.clear()
        await ledger.close()


async def test_resume_inside_collect_facts_window_is_not_rolled_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from nika.contracts import TaskStatus
    from nika.watch import watches as watches_mod

    entered = asyncio.Event()
    release = asyncio.Event()

    async def _gated_facts(watch: object, env: object = None) -> dict[str, object]:
        del watch, env
        entered.set()
        await release.wait()
        return {"exit_code": 0, "count": 1}

    monkeypatch.setattr(watches_mod, "collect_watch_facts", _gated_facts)
    ledger = NikaLedger(tmp_path / "settle_race.db")
    try:
        runner, wid = await _seed_paused_watch(ledger)
        await runner.control_watch(wid, "run_now")
        w = await ledger.get_watch(wid)
        assert w is not None and w.lease_task_id
        await ledger.set_task_status(w.lease_task_id, TaskStatus.DONE)

        settle_task = asyncio.create_task(runner.reconcile_watches())
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        # User explicitly resumes while _settle_watch is awaiting facts.
        await runner.control_watch(wid, "resume")
        release.set()
        await settle_task

        settled = await ledger.get_watch(wid)
        assert settled is not None
        assert settled.state == "sleeping", settled.state
        assert settled.next_check_at is not None
    finally:
        await ledger.close()
