"""Regression tests for PR #116 unified retrieval and usage observability."""

from __future__ import annotations

import sqlite3
import threading
from datetime import UTC, datetime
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
                    specialist="main", provider_name="p", model_id="m",
                    input_tokens=100, output_tokens=50, cached_tokens=0,
                    est_cost_usd=0.01, thread_key=tid,
                )
            )
        await ledger.record_usage(
            UsageEvent(
                specialist="main", provider_name="p", model_id="m",
                input_tokens=40, output_tokens=10, cached_tokens=0,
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
                r for r in all_resp["rankings"]["workspaces"] if r["workspace"] == "local"
            )
            filtered = (
                await client.get(
                    "/api/dashboard/usage",
                    params={"group_by": "workspace", "workspaces": "local"},
                )
            ).json()
            assert filtered["totals"]["input_tokens"] == local_rank["input_tokens"]
            assert filtered["totals"]["est_cost_usd"] == local_rank["est_cost_usd"]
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
                    specialist="main", provider_name="p", model_id="m",
                    input_tokens=10, output_tokens=5, cached_tokens=0,
                    est_cost_usd=0.001, thread_key="web:x",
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
                assert data["rankings"]["workspaces"][0]["workspace"] == expected_ws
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
                            "/api/dashboard/usage", params={"group_by": "workspace"}
                        )
                    ).json()
                    assert moved["rankings"]["workspaces"][0]["workspace"] == "/ws/moved"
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
                specialist="main", provider_name="p", model_id="m",
                input_tokens=10 + idx, output_tokens=5, cached_tokens=0,
                est_cost_usd=0.001 * (idx + 1),
                task_id=f"task_{idx % 3}", thread_key="web:t",
            )
        )
    statements: list[str] = []
    orig_read = ledger._read_fast

    async def _spy_read(fn: Any) -> Any:
        def _wrapped(conn: sqlite3.Connection) -> Any:
            conn.set_trace_callback(statements.append)
            try:
                return fn(conn)
            finally:
                conn.set_trace_callback(None)

        return await orig_read(_wrapped)

    ledger._read_fast = _spy_read  # type: ignore[method-assign]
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
