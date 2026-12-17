"""Regression tests for PR #116 unified retrieval and usage observability."""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from nika.contracts import UsageEvent
from nika.storage.db import NikaLedger
from nika.web import http_dashboard
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app


def _make_app(ledger: NikaLedger, attachments: Any = None) -> Any:
    auth = SingleUserAuth.from_plaintext("pw")
    deps = HttpDaemonDeps(
        feishu_adapter=None,  # type: ignore[arg-type]
        auth=auth,
        ledger=ledger,
        attachments=attachments,
    )
    return create_http_app(deps)


async def _login(client: httpx.AsyncClient) -> None:
    resp = await client.post("/auth/login", json={"password": "pw"})
    client.cookies.set("nika_session", resp.cookies["nika_session"])


async def test_legacy_approval_and_attachment_search_respect_filters(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "s.db")
    fake_store = SimpleNamespace(
        _index_lock=threading.Lock(),
        _index={
            "att_1": SimpleNamespace(
                attachment_id="att_1",
                kind="image",
                filename="shot.png",
                mime_type="image/png",
                size_bytes=10,
            )
        },
    )
    app = _make_app(ledger, fake_store)
    now = datetime.now(UTC).replace(microsecond=0)

    def _seed(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO threads(thread_key, source, workspace, updated_at) "
            "VALUES ('web:t1', 'web', '/ws/a', ?)",
            (now.isoformat(),),
        )
        conn.execute(
            "INSERT INTO tasks(task_id, thread_key, session_id, kind, "
            "specialist, depth, prompt, status, created_at, updated_at, "
            "granted_approval_scope) VALUES ('task_legacy', 'web:t1', "
            "'sess_1', 'ingress', 'coder', 0, 'legacy', 'done', "
            "'2020-01-01T00:00:00+00:00', '2020-01-01T00:00:00+00:00', "
            "'git push --force')"
        )

    await ledger._run_write(_seed)
    await ledger.upsert_attachment_meta(
        attachment_id="att_1",
        session_id="sess_1",
        thread_key="web:t1",
        kind="image",
        filename="shot.png",
        mime_type="image/png",
        size_bytes=10,
        created_at="2020-01-01T00:00:00+00:00",
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as client:
            await _login(client)
            r1 = await client.get(
                "/api/search",
                params={
                    "kind": "approval",
                    "q": "zzzz_no_match_9999",
                    "from": "2025-01-01",
                    "to": "2025-12-31",
                },
            )
            assert r1.json()["hits"] == []

            r_match = await client.get(
                "/api/search",
                params={
                    "kind": "approval",
                    "q": "force",
                    "from": "2020-01-01",
                    "to": "2020-12-31",
                },
            )
            assert len(r_match.json()["hits"]) == 1

            r2 = await client.get(
                "/api/search",
                params={
                    "kind": "attachment",
                    "specialist": "coder",
                    "from": "2025-01-01",
                    "to": "2025-12-31",
                },
            )
            assert r2.json()["hits"] == []

            r3 = await client.get(
                "/api/search",
                params={
                    "kind": "attachment",
                    "specialist": "coder",
                    "from": "2020-01-01",
                    "to": "2020-12-31",
                },
            )
            hits = r3.json()["hits"]
            assert len(hits) == 1
            assert hits[0]["specialist"] == "coder"

            meta = await ledger.list_attachments_meta()
            assert meta[0]["session_id"] == "sess_1"
            assert meta[0]["created_at"] == "2020-01-01T00:00:00+00:00"
    finally:
        await ledger.close()


async def test_usage_workspace_local_bucket_matches_rankings(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "ws.db")
    app = _make_app(ledger)
    try:
        for tid in ("t_local", "t_proj"):
            await ledger.record_usage(
                UsageEvent(
                    specialist="main",
                    provider_name="p",
                    model_id="m",
                    input_tokens=100,
                    output_tokens=50,
                    cached_tokens=0,
                    est_cost_usd=0.01,
                    thread_key=tid,
                )
            )
        await ledger.record_usage(
            UsageEvent(
                specialist="main",
                provider_name="p",
                model_id="m",
                input_tokens=40,
                output_tokens=10,
                cached_tokens=0,
                est_cost_usd=0.005,
            )
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as client:
            await _login(client)
            all_resp = (
                await client.get(
                    "/api/dashboard/usage",
                    params={"group_by": "workspace"},
                )
            ).json()
            local_rank = next(
                r
                for r in all_resp["rankings"]["workspaces"]
                if r["workspace"] == "local"
            )
            filtered = (
                await client.get(
                    "/api/dashboard/usage",
                    params={"group_by": "workspace", "workspaces": "local"},
                )
            ).json()
            assert (
                filtered["totals"]["input_tokens"] == local_rank["input_tokens"]
            )
            assert (
                filtered["totals"]["est_cost_usd"] == local_rank["est_cost_usd"]
            )
    finally:
        await ledger.close()


async def test_usage_cache_isolated_per_db_and_invalidated_on_workspace_update(
    tmp_path: Path,
) -> None:
    l1 = NikaLedger(tmp_path / "one.db")
    l2 = NikaLedger(tmp_path / "two.db")
    try:
        for led, ws in ((l1, "/ws/alpha"), (l2, "/ws/beta")):
            await led.record_usage(
                UsageEvent(
                    specialist="main",
                    provider_name="p",
                    model_id="m",
                    input_tokens=10,
                    output_tokens=5,
                    cached_tokens=0,
                    est_cost_usd=0.001,
                    thread_key="web:x",
                )
            )

            def _seed_thread(conn: Any, ws: str = ws) -> None:
                conn.execute(
                    "INSERT INTO threads(thread_key, source, workspace, updated_at) "
                    "VALUES ('web:x', 'web', ?, ?)",
                    (ws, datetime.now(UTC).isoformat()),
                )

            await led._run_write(_seed_thread)
        with http_dashboard._USAGE_CACHE_LOCK:
            http_dashboard._USAGE_CACHE.clear()
        for led, expected_ws in ((l1, "/ws/alpha"), (l2, "/ws/beta")):
            app = _make_app(led)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://t"
            ) as client:
                await _login(client)
                data = (
                    await client.get(
                        "/api/dashboard/usage", params={"group_by": "workspace"}
                    )
                ).json()
                assert (
                    data["rankings"]["workspaces"][0]["workspace"]
                    == expected_ws
                )
                if led is l1:
                    # Mutate threads.workspace only (no new usage_stats rows).
                    await led._run_write(
                        lambda c: c.execute(
                            "UPDATE threads SET workspace = '/ws/moved' "
                            "WHERE thread_key = 'web:x'"
                        )
                    )
                    moved = (
                        await client.get(
                            "/api/dashboard/usage",
                            params={"group_by": "workspace"},
                        )
                    ).json()
                    assert (
                        moved["rankings"]["workspaces"][0]["workspace"]
                        == "/ws/moved"
                    )
    finally:
        await l1.close()
        await l2.close()


async def test_usage_tasks_aggregates_in_sql_not_full_scan(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "tasks.db")
    for idx in range(30):
        await ledger.record_usage(
            UsageEvent(
                specialist="main",
                provider_name="p",
                model_id="m",
                input_tokens=10 + idx,
                output_tokens=5,
                cached_tokens=0,
                est_cost_usd=0.001 * (idx + 1),
                task_id=f"task_{idx % 3}",
                thread_key="web:t",
            )
        )
    statements: list[str] = []
    orig_read = ledger.read_usage_offloop

    async def _spy_read(fn: Any) -> Any:
        def _wrapped(conn: sqlite3.Connection) -> Any:
            conn.set_trace_callback(statements.append)
            try:
                return fn(conn)
            finally:
                conn.set_trace_callback(None)

        return await orig_read(_wrapped)

    ledger.read_usage_offloop = _spy_read  # type: ignore[method-assign]
    app = _make_app(ledger)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as client:
            await _login(client)
            statements.clear()
            resp = await client.get(
                "/api/dashboard/usage/tasks", params={"limit": 2}
            )
            assert resp.status_code == 200
            data = resp.json()
            assert len(data["items"]) == 2
            task_sql = [
                s
                for s in statements
                if "FROM usage_stats u" in s and "LEFT JOIN tasks" in s
            ]
            assert any("GROUP BY" in s.upper() for s in task_sql), task_sql
    finally:
        await ledger.close()


async def test_usage_cache_not_busted_by_unrelated_writes_and_stable_key(
    tmp_path: Path,
) -> None:
    from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget

    ledger = NikaLedger(tmp_path / "cache_fp.db")
    app = _make_app(ledger)
    builds = 0
    orig = http_dashboard._query_usage_fast

    def _spy(conn: Any, flt: Any, group_by: Any) -> Any:
        nonlocal builds
        builds += 1
        return orig(conn, flt, group_by)

    http_dashboard._query_usage_fast = _spy
    try:
        await ledger.record_usage(
            UsageEvent(
                specialist="main",
                provider_name="p",
                model_id="m",
                input_tokens=10,
                output_tokens=5,
                cached_tokens=0,
                est_cost_usd=0.01,
            )
        )
        with http_dashboard._USAGE_CACHE_LOCK:
            http_dashboard._USAGE_CACHE.clear()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as client:
            await _login(client)
            for _ in range(2):
                await client.get("/api/dashboard/usage")
            assert builds == 1
            # Unrelated write (ingress_events/tasks/output_events) must NOT
            # invalidate the usage cache.
            for i in range(3):
                await ledger.accept_ingress(
                    IngressEnvelope(
                        f"ev-unrel-{i}",
                        "web",
                        "web:unrel",
                        "hi",
                        ReplyTarget(ReplyKind.WEB_ONLY),
                    )
                )
            for _ in range(3):
                await client.get("/api/dashboard/usage")
            assert builds == 1, (
                f"usage cache rebuilt {builds}x on unrelated writes"
            )
    finally:
        http_dashboard._query_usage_fast = orig
        await ledger.close()


async def test_usage_bucketing_and_tasks_fields_consistent_in_non_plus8_tz(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "tz.db")
    app = _make_app(ledger)
    try:
        # 2026-05-07 00:30 UTC+8 == 2026-05-06T16:30:00+00:00.
        # In America/New_York (UTC-4, tz_offset_min=-240) this is 2026-05-06 12:30.
        def _seed(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO threads(thread_key, source, workspace, updated_at) "
                "VALUES ('web:tz', 'web', '/ws/tz', '2026-05-06T16:00:00+00:00')"
            )
            conn.execute(
                "INSERT INTO tasks(task_id, thread_key, session_id, kind, "
                "specialist, depth, prompt, status, created_at, updated_at) "
                "VALUES ('task_tz', 'web:tz', 'sess_tz', 'ingress', 'coder', "
                "0, 'tz prompt', 'done', '2026-05-06T16:25:00+00:00', "
                "'2026-05-06T16:30:00+00:00')"
            )
            conn.execute(
                "INSERT INTO usage_stats(day_utc, day_local, specialist, "
                "provider_name, model_id, input_tokens, output_tokens, "
                "cached_tokens, est_cost_usd, purpose, status, ttft_ms, "
                "latency_ms, thread_key, task_id, session_id, created_at) "
                "VALUES ('2026-05-06', '2026-05-07', 'coder', 'prov', 'm1', "
                "1000, 500, 100, 0.25, 'inference', 'success', 120.0, 800.0, "
                "'web:tz', 'task_tz', 'sess_tz', '2026-05-06T16:30:00+00:00')"
            )

        await ledger._run_write(_seed)
        with http_dashboard._USAGE_CACHE_LOCK:
            http_dashboard._USAGE_CACHE.clear()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as client:
            await _login(client)
            usage = (
                await client.get(
                    "/api/dashboard/usage",
                    params={
                        "start": "2026-05-06",
                        "end": "2026-05-06",
                        "tz_offset_min": "-240",
                    },
                )
            ).json()
            assert usage["totals"]["total_tokens"] == 1500
            assert usage["totals"]["calls"] == 1
            assert round(usage["totals"]["est_cost_usd"], 2) == 0.25
            assert usage["totals"]["ttft_p50"] == 120.0
            # The single point in this one-day window must land on 2026-05-06
            # (NOT 2026-05-07 from the hardcoded UTC+8 day_local column).
            assert usage["series"][0]["day"] == "2026-05-06"
            assert usage["series"][0]["total_tokens"] == 1500, usage["series"]
            assert (
                usage["series"][0]["by_specialist"]["coder"]["tokens"] == 1500
            )

            # Seed a row at 01:30 UTC yesterday: in UTC-4 it belongs to the day
            # before yesterday 21:30, whereas UTC day_utc / hardcoded UTC+8
            # day_local say yesterday. Anchoring to yesterday keeps both local
            # dates strictly inside the trailing 14-day summary window even when
            # the test runs at UTC 00:00-04:00 (when UTC-4 is still yesterday).
            seed_day = datetime.now(UTC).date() - timedelta(days=1)
            early_utc = datetime(
                seed_day.year, seed_day.month, seed_day.day, 1, 30, tzinfo=UTC
            )
            seed_day_ny = (
                (early_utc + timedelta(minutes=-240)).date().isoformat()
            )
            seed_day_utc = early_utc.date().isoformat()
            assert seed_day_ny != seed_day_utc

            def _seed_recent(conn: sqlite3.Connection) -> None:
                conn.execute(
                    "INSERT INTO usage_stats(day_utc, day_local, specialist, "
                    "provider_name, model_id, input_tokens, output_tokens, "
                    "cached_tokens, est_cost_usd, created_at) "
                    "VALUES (?, ?, 'main', 'prov', 'm1', 777, 0, 0, 0.0, ?)",
                    (seed_day_utc, seed_day_utc, early_utc.isoformat()),
                )

            await ledger._run_write(_seed_recent)
            summary = (
                await client.get(
                    "/api/dashboard/summary",
                    params={"tz_offset_min": "-240"},
                )
            ).json()
            by_day = {d["day"]: d for d in summary["usage_daily"]}
            assert by_day[seed_day_ny]["input_tokens"] == 777, summary[
                "usage_daily"
            ]
            assert by_day[seed_day_utc]["input_tokens"] == 0, summary[
                "usage_daily"
            ]

            # Also pin the UTC 00:15 boundary (UTC-4 is still yesterday).
            midnight_utc = datetime.combine(
                datetime.now(UTC).date(), datetime.min.time(), tzinfo=UTC
            ) + timedelta(minutes=15)
            midnight_summary = await ledger._read_fast(
                lambda conn: http_dashboard._build_summary_payload(
                    conn,
                    now_utc=midnight_utc,
                    tz_offset_min=-240,
                    daily_warn_usd=0.0,
                )
            )
            midnight_by_day = {
                d["day"]: d for d in midnight_summary["usage_daily"]
            }
            assert midnight_by_day[seed_day_ny]["input_tokens"] == 777
            assert midnight_by_day[seed_day_utc]["input_tokens"] == 0

            # Pin the UTC 04:30 winter gap: America/New_York (UTC-5) is still
            # on the previous local day while the requested fixed offset -240
            # (UTC-4) has already crossed midnight. Summary must follow the
            # explicit tz_offset_min, never the host zone's DST rules.
            winter_gap_utc = datetime(2026, 12, 16, 4, 30, tzinfo=UTC)
            winter_summary = await ledger._read_fast(
                lambda conn: http_dashboard._build_summary_payload(
                    conn,
                    now_utc=winter_gap_utc,
                    tz_offset_min=-240,
                    daily_warn_usd=0.0,
                )
            )
            assert winter_summary["today"]["date"] == "2026-12-16"
            winter_days = [d["day"] for d in winter_summary["usage_daily"]]
            assert winter_days[-1] == "2026-12-16"
            assert winter_days[0] == "2026-12-03"

            tasks = (
                await client.get(
                    "/api/dashboard/usage/tasks",
                    params={
                        "start": "2026-05-06",
                        "end": "2026-05-06",
                        "tz_offset_min": "-240",
                    },
                )
            ).json()
            assert tasks["total_groups"] == 1
            item = tasks["items"][0]
            assert item["specialist"] == "coder", item
            assert item["session_id"] == "sess_tz", item
            assert item["total_tokens"] == 1500
            assert item["calls"] == 1
            assert item["avg_ttft_ms"] == 120.0
    finally:
        await ledger.close()
