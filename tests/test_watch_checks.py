"""Watch GitHub CI check-runs polling and owner-thread notification tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from nika.core.tools import NikaToolRuntime
from nika.runtime.scheduler import NikaScheduler
from nika.storage.watch_expr import evaluate
from nika.watch.watches import WatchRunner, _event_matches, collect_watch_facts
from tests.support import (
    StaticModelProvider,
    build_ledger_store,
    make_scheduler_deps,
)


def _ci_http(
    calls: list[dict[str, str]], *, conclusion: str = "failure"
) -> httpx.AsyncClient:
    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            {
                "url": str(request.url),
                "etag": request.headers.get("if-none-match", ""),
            }
        )
        path = request.url.path
        if path.endswith("/pulls"):
            return httpx.Response(
                200, json=[{"number": 7, "head": {"sha": "abc123"}}]
            )
        if path.endswith("/check-runs"):
            if request.headers.get("if-none-match") == 'W/"c1"':
                return httpx.Response(304)
            return httpx.Response(
                200,
                headers={"etag": 'W/"c1"'},
                json={
                    "check_runs": [
                        {
                            "id": 99,
                            "name": "pytest",
                            "status": "completed",
                            "conclusion": conclusion,
                            "html_url": "https://github.com/acme/demo/runs/99",
                            "head_sha": "abc123",
                            "output": {"summary": "2 failed tests"},
                        }
                    ]
                },
            )
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(_handler))


async def test_poll_github_checks_inserts_dedups_and_tracks_conclusion(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "ci.db")
    sched = NikaScheduler(
        make_scheduler_deps(
            storage, StaticModelProvider("ok"), NikaToolRuntime()
        )
    )
    calls: list[dict[str, str]] = []
    http = _ci_http(calls)
    runner = WatchRunner(storage.ledger, sched, http_client=http, env={})
    try:
        w = await storage.ledger.create_watch(
            owner_thread_key="web:owner",
            name="CI",
            goal="Watch CI",
            wake_spec={"github": {"repo": "acme/demo", "kinds": ["checks"]}},
            match_expr='conclusion in ["failure", "timed_out", "cancelled"]',
            until_expr='conclusion == "success"',
        )
        await runner._poll_github(w)
        events = await storage.ledger.list_watch_events(w.watch_id, limit=10)
        assert len(events) == 1
        ev = events[0]
        assert ev.kind == "github.check_run"
        assert ev.dedup_key == "abc123:99:failure"
        data = ev.payload["data"]
        assert data["name"] == "pytest"
        assert data["conclusion"] == "failure"
        assert data["html_url"] == "https://github.com/acme/demo/runs/99"
        assert data["head_sha"] == "abc123"
        assert data["summary"] == "2 failed tests"
        w1 = await storage.ledger.get_watch(w.watch_id)
        assert w1 is not None
        assert _event_matches(w1, ev)
        facts = await collect_watch_facts(w1, env={})
        assert not evaluate(w1.until_expr, facts)

        await runner._poll_github(w1)
        assert calls[-1]["etag"] == 'W/"c1"'
        assert len(await storage.ledger.list_watch_events(w.watch_id)) == 1
    finally:
        await http.aclose()
        await sched.close()
        await storage.close()


async def test_ci_failure_queues_notice_to_owner_thread_without_focus_steal(
    tmp_path: Path,
) -> None:
    from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget

    storage = build_ledger_store(tmp_path / "notify.db")
    sched = NikaScheduler(
        make_scheduler_deps(
            storage,
            StaticModelProvider("watch woke", "owner ack"),
            NikaToolRuntime(),
        )
    )
    http = _ci_http([])
    runner = WatchRunner(storage.ledger, sched, http_client=http, env={})
    sched.watch_runner = runner
    try:
        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                "ev_own1", "web", "web:owner", "initial work",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        await storage.ledger.settle_delivered(dec.task.task_id, "fm0", "done")
        before_focus = await storage.ledger.get_focus_specialist("web:owner")

        w = await storage.ledger.create_watch(
            owner_thread_key="web:owner",
            name="CI",
            goal="Watch CI",
            wake_spec={"github": {"repo": "acme/demo", "kinds": ["checks"]}},
            match_expr='conclusion == "failure"',
            max_wakes=10,
        )
        await runner._poll_events(w)
        await sched.drain()

        tasks = await storage.ledger.list_tasks_for_thread("web:owner")
        notices = [t for t in tasks if t.task_id != dec.task.task_id]
        assert notices, "expected a queued notice on owner_thread_key"
        notice = notices[0]
        assert "pytest" in notice.prompt
        assert "https://github.com/acme/demo/runs/99" in notice.prompt
        assert "2 failed tests" in notice.prompt
        after_focus = await storage.ledger.get_focus_specialist("web:owner")
        assert after_focus == before_focus
        assert "[来自 牢大" not in notice.prompt
    finally:
        await http.aclose()
        await sched.close()
        await storage.close()


async def test_watch_ctl_create_github_checks_sets_ci_defaults(
    tmp_path: Path,
) -> None:
    from nika.contracts import SessionIdentity, SpecialistId, TaskKind
    from nika.watch.watches import register_watch_tools

    storage = build_ledger_store(tmp_path / "ctl.db")
    runtime = NikaToolRuntime()
    runtime.bind_session(
        SessionIdentity(
            session_id="s1", task_id="t1",
            specialist=SpecialistId.MAIN, kind=TaskKind.INGRESS,
        )
    )
    register_watch_tools(runtime, storage.ledger)
    try:
        res = await runtime.invoke_direct(
            "watch_ctl",
            {
                "action": "create",
                "name": "CI",
                "goal": "watch main CI",
                "github_repo": "acme/demo",
                "github_checks": "main",
                "plan_first": True,
            },
            session_id="s1",
        )
        assert not res.is_error, res.content
        watches = await storage.ledger.list_watches()
        assert len(watches) == 1
        w = watches[0]
        assert w.wake_spec["github"]["kinds"] == ["issues", "pulls", "checks"]
        expected = 'conclusion in ["failure", "timed_out", "cancelled"]'
        assert w.match_expr == expected
        assert w.until_expr == 'conclusion == "success"'
        assert w.max_wakes == 10
    finally:
        await storage.close()


async def test_ci_watch_completes_when_check_turns_green(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "green.db")
    sched = NikaScheduler(
        make_scheduler_deps(
            storage,
            StaticModelProvider("woken", "settled"),
            NikaToolRuntime(),
        )
    )
    http = _ci_http([], conclusion="success")
    runner = WatchRunner(storage.ledger, sched, http_client=http, env={})
    try:
        w = await storage.ledger.create_watch(
            owner_thread_key="web:owner",
            name="CI",
            goal="Watch branch CI",
            wake_spec={
                "github": {
                    "repo": "acme/demo", "kinds": ["checks"], "ref": "main"
                }
            },
            match_expr="conclusion == 'success'",
            until_expr='conclusion == "success"',
            max_wakes=10,
        )
        await runner._poll_events(w)
        await sched.drain()
        done = await storage.ledger.get_watch(w.watch_id)
        assert done is not None and done.state == "done"
        assert done.last_receipt["until_satisfied"] is True
    finally:
        await http.aclose()
        await sched.close()
        await storage.close()


async def test_watch_ci_completes_on_poll_when_checks_turn_green(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime

    storage = build_ledger_store(tmp_path / "watch_green_settle.db")
    sched = NikaScheduler(
        make_scheduler_deps(storage, StaticModelProvider(), NikaToolRuntime())
    )
    state = {"conclusion": "in_progress"}

    def _handler(request: httpx.Request) -> httpx.Response:
        if "/check-runs" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "check_runs": [
                        {
                            "id": 1,
                            "name": "build",
                            "status": "completed",
                            "conclusion": state["conclusion"],
                            "head_sha": "sha1",
                            "html_url": "https://github.com/acme/demo/runs/1",
                            "updated_at": "2026-12-13T02:00:00Z",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    http = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    runner = WatchRunner(
        storage.ledger,
        sched,
        http_client=http,
        env={"GITHUB_TOKEN": "token"},
    )
    try:
        w = await storage.ledger.create_watch(
            owner_thread_key="web:owner",
            name="CI green",
            goal="Watch CI until green",
            wake_spec={
                "interval_sec": 60,
                "github": {
                    "repo": "acme/demo",
                    "kinds": ["checks"],
                    "ref": "feat/ci",
                },
            },
            match_expr='conclusion in ["failure", "timed_out", "cancelled"]',
            until_expr='conclusion == "success"',
            step_prompt="CI failed",
        )
        await runner.poll_due(now=datetime(2026, 12, 13, 2, 0, 0, tzinfo=UTC))
        first = await storage.ledger.get_watch(w.watch_id)
        assert first is not None and first.state == "sleeping"

        state["conclusion"] = "success"
        await runner.poll_due(now=datetime(2026, 12, 13, 2, 2, 0, tzinfo=UTC))
        done = await storage.ledger.get_watch(w.watch_id)
        assert done is not None and done.state == "done"
        assert done.last_receipt["until_satisfied"] is True
        assert done.next_check_at is None
        assert await runner.wake_now(w.watch_id, "timer") is None
    finally:
        await http.aclose()
        await sched.close()
        await storage.close()


def test_watch_ctl_schema_exposes_github_checks() -> None:
    from nika.watch.watches import WATCH_CTL_ACTION_SCHEMA

    assert "github_checks" in WATCH_CTL_ACTION_SCHEMA.actions["create"].properties


def _multi_check_http(runs: list[dict[str, Any]]) -> httpx.AsyncClient:
    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"check_runs": runs})

    return httpx.AsyncClient(transport=httpx.MockTransport(_handler))


async def test_watch_checks_aggregates_latest_runs_not_last_item(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime

    storage = build_ledger_store(tmp_path / "agg.db")
    sched = NikaScheduler(
        make_scheduler_deps(
            storage,
            StaticModelProvider("ci failed", "ci fixed"),
            NikaToolRuntime(),
        )
    )
    mixed_runs = [
        {
            "id": 1,
            "name": "pytest",
            "status": "completed",
            "conclusion": "failure",
            "html_url": "https://example.com/1",
            "head_sha": "abc123",
            "output": {"summary": "fail"},
        },
        {
            "id": 2,
            "name": "lint",
            "status": "completed",
            "conclusion": "success",
            "html_url": "https://example.com/2",
            "head_sha": "abc123",
            "output": {"summary": "ok"},
        },
    ]
    http = _multi_check_http(mixed_runs)
    runner = WatchRunner(storage.ledger, sched, http_client=http, env={})
    try:
        w = await storage.ledger.create_watch(
            owner_thread_key="web:owner",
            name="CI",
            goal="Watch CI",
            wake_spec={
                "github": {
                    "repo": "acme/demo", "kinds": ["checks"], "ref": "abc123"
                }
            },
            match_expr='conclusion == "failure"',
            until_expr='conclusion == "success"',
            max_wakes=10,
        )
        await runner._poll_events(w)
        await sched.drain()
        fresh = await storage.ledger.get_watch(w.watch_id)
        assert fresh is not None and fresh.cursor.get("conclusion") == "failure"
        task = await storage.ledger.get_task(fresh.lease_task_id)  # type: ignore[arg-type]
        await runner._settle_watch(fresh, task, datetime.now(UTC))
        after_fail = await storage.ledger.get_watch(w.watch_id)
        assert after_fail is not None and after_fail.state != "done"

        green_runs = [
            {
                "id": 3,
                "name": "pytest",
                "status": "completed",
                "conclusion": "success",
                "html_url": "https://example.com/3",
                "head_sha": "abc123",
                "output": {"summary": "pass"},
            },
            mixed_runs[1],
        ]
        await http.aclose()
        http = _multi_check_http(green_runs)
        runner._http = http
        await runner._poll_github(after_fail)
        green = await storage.ledger.get_watch(w.watch_id)
        assert green is not None and green.cursor.get("conclusion") == "success"
    finally:
        await http.aclose()
        await sched.close()
        await storage.close()
