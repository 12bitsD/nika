"""Milestone 1 (#112): pricing safety, v19 usage lineage, watch safety, APIs."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from nextloop import (
    CandidateRequest,
    Event,
    EventType,
    FinishReason,
    ModelResponse,
    ModelUsage,
    ProviderError,
    SurfaceOp,
)

from nika.config import ModelEntry, load_nika_config
from nika.contracts import TaskStatus
from nika.core.context_meter import SessionContextMeter, cache_hit_rate
from nika.core.tools import NikaToolRuntime
from nika.im.feishu import FeishuAdapter
from nika.model_catalog import ModelCatalogStore
from nika.models.models import (
    USAGE_LINEAGE,
    RoutingModelProvider,
    UsageEvent,
    estimate_cost_usd,
)
from nika.runtime.scheduler import NikaScheduler
from nika.storage.db import NikaLedger
from nika.storage.ledger_records import SCHEMA_VERSION
from nika.watch.watches import WatchRunner, watch_wire_dict
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import (
    AckModelProvider,
    build_ledger_store,
    make_scheduler_deps,
)

pytestmark = pytest.mark.asyncio


class _NoopSched:
    async def emit_control(self, *a: Any, **kw: Any) -> None:
        return None


def _make_app(
    ledger: NikaLedger,
    *,
    tmp_path: Path,
    scheduler: Any = None,
    router: Any = None,
) -> Any:
    auth = SingleUserAuth.from_plaintext("pw")
    return create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=cast(Any, scheduler or _NoopSched()),
                allowlist=frozenset({"ou_owner"}),
            ),
            auth=auth,
            ledger=ledger,
            scheduler=scheduler,
            memory_dir=tmp_path / "memory",
            model_router=router,
        )
    )


async def _login(client: httpx.AsyncClient) -> None:
    res = await client.post("/auth/login", json={"password": "pw"})
    client.cookies.set("nika_session", res.cookies["nika_session"])


async def test_model_upsert_preserves_omitted_pricing_and_explicit_zero(
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        '[providers.prov]\nprotocol = "openai"\n'
        'base_url = "https://api.example.com/v1"\n'
        'api_key_env = "TEST_KEY"\n'
        '[models.pro]\nprovider = "prov"\nmodel_id = "pro-v1"\n'
        "input_cost_per_1m = 2.5\noutput_cost_per_1m = 10.0\n"
        "cached_input_cost_per_1m = 0.25\n",
        encoding="utf-8",
    )
    cfg = load_nika_config(cfg_path)
    store = ModelCatalogStore(tmp_path / "model_catalog.toml")
    router = RoutingModelProvider.from_config(
        cfg, {"TEST_KEY": "dummy"}, catalog_store=store
    )
    ledger = NikaLedger(tmp_path / "m.db")
    try:
        app = _make_app(ledger, tmp_path=tmp_path, router=router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await _login(client)
            # Omitted pricing fields (Web UI save) must not wipe rates.
            res = await client.put(
                "/api/models/pro",
                json={
                    "model_id": "pro-v1",
                    "provider": "prov",
                    "vision": True,
                    "context_window": 128000,
                },
            )
            assert res.status_code == 200, res.text
            m = router._models["pro"]
            assert m.input_cost_per_1m == 2.5
            assert m.output_cost_per_1m == 10.0
            assert m.cached_input_cost_per_1m == 0.25
            listed = (await client.get("/api/models")).json()
            entry = next(
                x for x in listed["models"] if x["alias"] == "pro"
            )
            assert entry["priced"] is True
            assert entry["input_cost_per_1m"] == 2.5
            assert entry["cached_input_cost_per_1m"] == 0.25
            # Reload from disk must still preserve base config pricing.
            reloaded = load_nika_config(cfg_path).models["pro"]
            assert reloaded.input_cost_per_1m == 2.5
            assert reloaded.output_cost_per_1m == 10.0
            assert reloaded.cached_input_cost_per_1m == 0.25
            # Explicit zero must be honored and persisted.
            res0 = await client.put(
                "/api/models/pro",
                json={
                    "model_id": "pro-v1",
                    "provider": "prov",
                    "input_cost_per_1m": 0,
                    "output_cost_per_1m": 0,
                },
            )
            assert res0.status_code == 200
            assert router._models["pro"].input_cost_per_1m == 0.0
            reloaded0 = load_nika_config(cfg_path).models["pro"]
            assert reloaded0.input_cost_per_1m == 0.0
            listed0 = (await client.get("/api/models")).json()
            entry0 = next(
                x for x in listed0["models"] if x["alias"] == "pro"
            )
            assert entry0["priced"] is False
            bad = await client.put(
                "/api/models/pro",
                json={"model_id": "pro-v1", "input_cost_per_1m": -1},
            )
            assert bad.status_code == 400
    finally:
        await ledger.close()
        await router.close()


async def test_estimate_cost_usd_protocol_cache_and_no_early_rounding() -> (
    None
):
    oai = ModelEntry(
        alias="o",
        provider="p",
        model_id="m",
        input_cost_per_1m=1.0,
        output_cost_per_1m=2.0,
        cached_input_cost_per_1m=0.1,
    )
    # OpenAI: prompt_tokens=1000 includes 900 cached -> 100 uncached.
    c_oai = estimate_cost_usd(
        oai, ModelUsage(1000, 100, 900), protocol="openai"
    )
    assert c_oai == pytest.approx((100 * 1.0 + 900 * 0.1 + 100 * 2.0) / 1e6)
    # Anthropic: input_tokens=100 excludes 900 cached.
    c_anth = estimate_cost_usd(
        oai, ModelUsage(100, 100, 900), protocol="anthropic"
    )
    assert c_anth == pytest.approx(c_oai)
    # Sub-micro-USD values must not round to zero per call.
    cheap = ModelEntry(
        alias="c", provider="p", model_id="m", input_cost_per_1m=0.1
    )
    tiny = estimate_cost_usd(cheap, ModelUsage(1, 0, 0))
    assert tiny == pytest.approx(1e-7)
    assert tiny > 0.0


async def test_v18_to_v19_migration_and_light_tables(tmp_path: Path) -> None:
    assert SCHEMA_VERSION >= 19
    db_path = tmp_path / "legacy.db"
    seed = NikaLedger(db_path)
    await seed.close()
    raw = sqlite3.connect(db_path)
    # Rebuild a v18-shaped usage_stats table with pre-v19 rows.
    raw.execute("DROP TABLE IF EXISTS usage_stats")
    raw.execute(
        "CREATE TABLE usage_stats ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, day_utc TEXT NOT NULL, "
        "specialist TEXT NOT NULL, provider_name TEXT NOT NULL, "
        "model_id TEXT NOT NULL, input_tokens INTEGER NOT NULL DEFAULT 0, "
        "output_tokens INTEGER NOT NULL DEFAULT 0, "
        "cached_tokens INTEGER NOT NULL DEFAULT 0, "
        "est_cost_usd REAL NOT NULL DEFAULT 0.0, "
        "created_at TEXT NOT NULL, watch_id TEXT)"
    )
    raw.execute(
        "INSERT INTO usage_stats(day_utc, specialist, provider_name, "
        "model_id, input_tokens, created_at) VALUES "
        "('2026-12-12', 'main', 'p', 'm', 10, '2026-12-12T18:30:00Z')"
    )
    raw.execute("PRAGMA user_version = 18")
    raw.commit()
    raw.close()

    ledger = NikaLedger(db_path)
    try:
        ver = ledger._conn.execute("PRAGMA user_version").fetchone()[0]
        assert ver == SCHEMA_VERSION
        row = ledger._conn.execute(
            "SELECT day_local, purpose, status FROM usage_stats"
        ).fetchone()
        # 2026-12-12T18:30Z + 8h == 2026-12-13 02:30 Beijing.
        assert row["day_local"] == "2026-12-13"
        assert row["purpose"] == "inference"
        assert row["status"] == "success"
        idx_names = {
            r[0]
            for r in ledger._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
        for idx in (
            "usage_stats_local_cover_idx",
            "usage_stats_task_idx",
            "usage_stats_thread_idx",
            "usage_stats_created_idx",
        ):
            assert idx in idx_names

        await ledger.record_dreaming_run(
            run_id="dr_1", model_id="k3", status="running"
        )
        await ledger.finish_dreaming_run(
            "dr_1",
            status="done",
            input_tokens=1200,
            output_tokens=300,
            added_count=2,
            gate0_skipped=5,
            rejected_reasons=["noise"],
        )
        runs = await ledger.list_dreaming_runs()
        assert runs[0]["run_id"] == "dr_1"
        assert runs[0]["added_count"] == 2
        assert runs[0]["rejected_reasons"] == ["noise"]

        await ledger.record_task_approval(
            approval_id="ap_1",
            task_id="t_1",
            thread_key="web:t",
            action="requested",
            scope="bash",
            summary="run test " + ("sk-" + "1234567890abcdef1234"),
        )
        approvals = await ledger.list_task_approvals(task_id="t_1")
        assert approvals[0]["action"] == "requested"
        assert "sk-1234567890" not in approvals[0]["summary"]

        await ledger.upsert_attachment_meta(
            attachment_id="att_1",
            session_id="s_1",
            thread_key="web:t",
            kind="image",
            filename="shot.png",
            mime_type="image/png",
            size_bytes=42,
        )
        atts = await ledger.list_attachments_meta(session_id="s_1")
        assert atts[0]["attachment_id"] == "att_1"
    finally:
        await ledger.close()


async def test_record_usage_lineage_no_per_insert_sum_and_fallback_error(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "usage.db")

    class _Fail429:
        async def complete(
            self, request: Any, *, attempt: int, cancel: asyncio.Event
        ) -> Any:
            raise ProviderError(
                "HTTP 429 rate limited", retryable=True, code="429"
            )

        async def complete_with_preview(
            self,
            request: Any,
            *,
            attempt: int,
            cancel: asyncio.Event,
            emit: Any,
        ) -> Any:
            raise ProviderError(
                "HTTP 429 rate limited", retryable=True, code="429"
            )

    class _OkProvider:
        async def complete(
            self, request: Any, *, attempt: int, cancel: asyncio.Event
        ) -> Any:
            return ModelResponse(
                content="ok",
                finish_reason=FinishReason.STOP,
                usage=ModelUsage(input_tokens=100, output_tokens=20),
            )

    entry_fast = ModelEntry(
        alias="fast",
        provider="primary",
        model_id="m-fast",
        fallback="safe",
        input_cost_per_1m=2.0,
        output_cost_per_1m=4.0,
    )
    entry_safe = ModelEntry(
        alias="safe",
        provider="backup",
        model_id="m-safe",
        input_cost_per_1m=2.0,
        output_cost_per_1m=4.0,
    )
    router = RoutingModelProvider(
        models={"fast": entry_fast, "safe": entry_safe},
        backends={"fast": _Fail429(), "safe": _OkProvider()},
        specialist="coder",
        model_alias="fast",
        usage_recorder=ledger.record_usage,
    )
    try:
        tok = USAGE_LINEAGE.set(("web:projA", "task_99", ""))
        try:
            await router.complete(
                CandidateRequest("sess_99", 1, 1, (), ()),
                attempt=1,
                cancel=asyncio.Event(),
            )
        finally:
            USAGE_LINEAGE.reset(tok)
        rows = ledger._conn.execute(
            "SELECT * FROM usage_stats ORDER BY id ASC"
        ).fetchall()
        assert len(rows) == 2
        err_row, ok_row = rows[0], rows[1]
        assert err_row["status"] == "error"
        assert err_row["error_kind"] == "rate_limit"
        assert err_row["provider_name"] == "primary"
        assert err_row["thread_key"] == "web:projA"
        assert err_row["task_id"] == "task_99"
        assert err_row["session_id"] == "sess_99"
        assert err_row["latency_ms"] >= 0.0
        assert ok_row["status"] == "success"
        assert ok_row["provider_name"] == "backup"
        assert ok_row["specialist"] == "coder"
        assert ok_row["latency_ms"] >= 0.0

        # Second and subsequent record_usage calls must not re-SUM the day.
        statements: list[str] = []
        ledger._conn.set_trace_callback(statements.append)
        t1 = await ledger.record_usage(
            UsageEvent("coder", "backup", "m-safe", 100, 50, 0, 0.01)
        )
        t2 = await ledger.record_usage(
            UsageEvent("coder", "backup", "m-safe", 100, 50, 0, 0.02)
        )
        ledger._conn.set_trace_callback(None)
        sum_queries = [
            s for s in statements if "SUM(est_cost_usd)" in s.upper()
        ]
        assert sum_queries == []
        assert t2 == pytest.approx(t1 + 0.02)
    finally:
        await router.close()
        await ledger.close()


async def test_btw_and_compact_purpose_and_hud_consistency(
    tmp_path: Path,
) -> None:
    # Anthropic hit-rate denominator: cached / (uncached + cached).
    assert cache_hit_rate(100, 900, includes_cached=False) == 0.9
    assert cache_hit_rate(0, 500, includes_cached=False) == 1.0
    assert cache_hit_rate(1000, 910) == 0.91

    # Failed attempt with real token usage must still count in HUD totals.
    meter = SessionContextMeter()

    ev = Event(
        seq=1,
        event_id="e1",
        session_id="s1",
        turn=1,
        step=1,
        attempt=1,
        event_type=EventType.ASSISTANT_ATTEMPT,
        writer_epoch=1,
        surface_op=SurfaceOp.NONE,
        occurred_at="2026-12-13T00:00:00Z",
        payload={
            "status": "error",
            "purpose": "inference",
            "usage": {
                "input_tokens": 500,
                "output_tokens": 20,
                "cached_input_tokens": 100,
            },
        },
    )
    meter.fold_full([ev], last_seq=1)
    snap = meter.snapshot(session_id="s1", specialist="main")
    assert snap["totals"]["input_tokens"] == 500
    assert snap["totals"]["output_tokens"] == 20
    assert snap["last_call"] is None

    # /btw preserves thread_key and records purpose='btw'.
    class _BtwUsageBackend:
        async def complete(
            self, request: Any, *, attempt: int, cancel: asyncio.Event
        ) -> Any:
            return ModelResponse(
                content="pong",
                finish_reason=FinishReason.STOP,
                usage=ModelUsage(input_tokens=11, output_tokens=7),
            )

    storage = build_ledger_store(tmp_path / "btw.db")
    entry = ModelEntry(alias="fast", provider="mock", model_id="m")
    router = RoutingModelProvider(
        models={"fast": entry},
        backends={"fast": _BtwUsageBackend()},
        specialist="main",
        model_alias="fast",
        usage_recorder=storage.ledger.record_usage,
    )
    sched = NikaScheduler(
        make_scheduler_deps(storage, router, NikaToolRuntime())
    )
    try:
        ans = await sched.run_btw_once(
            thread_key="web:btw_origin", question="ping"
        )
        assert ans
        row = storage.ledger._conn.execute(
            "SELECT thread_key, purpose, session_id FROM usage_stats"
        ).fetchone()
        assert row["thread_key"] == "web:btw_origin"
        assert row["purpose"] == "btw"
        assert row["session_id"] != ""

        # Manual /compact records purpose='compact' with thread & session.
        from nextloop import Message, NewEvent
        from nextloop.events.codec import message_to_data

        from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
        from nika.runtime.compact_ops import _execute_compact

        dec = await storage.ledger.accept_ingress(
            IngressEnvelope(
                event_id="web:cmp_1",
                source="web",
                thread_key="web:btw_origin",
                prompt="seed",
                reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        assert dec.task is not None
        sid = dec.task.session_id
        await storage.ledger.set_task_status(dec.task.task_id, TaskStatus.DONE)
        big_msg = message_to_data(Message("user", "long context " * 2000))
        epoch, seq, _ = await storage.store.attach_writer(sid, force=True)
        await storage.store.append(
            sid,
            epoch,
            seq + 1,
            [
                NewEvent(EventType.TURN_START, 1, 0),
                NewEvent(EventType.STEP_START, 1, 1),
                NewEvent(
                    EventType.USER_MESSAGE,
                    1,
                    1,
                    surface_op=SurfaceOp.APPEND,
                    payload={"message": big_msg, "input_id": "web:cmp_1"},
                ),
                NewEvent(
                    EventType.TURN_END, 1, 1, payload={"status": "succeeded"}
                ),
            ],
        )
        await _execute_compact(
            sched, thread_key="web:btw_origin", specialist="main", sid=sid
        )
        crow = storage.ledger._conn.execute(
            "SELECT thread_key, task_id, session_id, purpose "
            "FROM usage_stats WHERE purpose = 'compact'"
        ).fetchone()
        assert crow is not None
        assert crow["thread_key"] == "web:btw_origin"
        assert crow["task_id"] == ""
        assert crow["session_id"] == sid
    finally:
        await sched.close()
        await router.close()
        await storage.close()


async def test_watch_cron_once_rerun_pause_delete_and_redaction(
    tmp_path: Path,
) -> None:
    storage = build_ledger_store(tmp_path / "watch.db")
    sched = NikaScheduler(
        make_scheduler_deps(storage, AckModelProvider(), NikaToolRuntime())
    )
    runner = WatchRunner(storage.ledger, sched)
    sched.watch_runner = runner
    app = _make_app(storage.ledger, tmp_path=tmp_path, scheduler=sched)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await _login(client)
            # Invalid interval_sec -> 400, never 500.
            bad = await client.post(
                "/api/watches",
                json={"name": "x", "goal": "y", "interval_sec": "abc"},
            )
            assert bad.status_code == 400

            # Once schedule natural fire -> done -> manual run_now rerun OK.
            rec = await storage.ledger.create_schedule(
                kind="once",
                expr="2026-12-11T10:00:00Z",
                prompt="once task " + ("ghp_" + "1234567890abcdefghij"),
                next_run_at="2026-12-11T10:00:00Z",
            )
            sid = rec.schedule_id
            t1 = await storage.ledger.try_wake_watch(
                f"watch_{sid}", "timer", "go"
            )
            assert t1 is not None
            # Duplicate natural slot is an idempotent no-op, not IntegrityError.
            dup = await storage.ledger.try_wake_watch(
                f"watch_{sid}", "timer", "go"
            )
            assert dup is None
            await sched.launch_watch_task(t1)
            await asyncio.wait_for(
                sched._runs.wait_settled(t1.task_id), timeout=5
            )
            await runner.reconcile_watches()
            w_done = await storage.ledger.get_watch_by_schedule(sid)
            assert w_done is not None and w_done.state == "done"

            rerun = await client.post(
                f"/api/watches/{sid}/control", json={"action": "run_now"}
            )
            assert rerun.status_code == 200, rerun.text
            await sched.drain()
            runs = storage.ledger._conn.execute(
                "SELECT COUNT(*) AS n FROM tasks WHERE thread_key = ?",
                (f"cron:{sid}",),
            ).fetchone()
            assert runs["n"] == 2

            # Second manual rerun must also avoid cron:<sid>:None collision.
            rerun2 = await client.post(
                f"/api/watches/{sid}/control", json={"action": "run_now"}
            )
            assert rerun2.status_code == 200, rerun2.text
            await sched.drain()

            # Redaction on watch list & wire dict.
            listed = (await client.get("/api/watches")).json()["watches"]
            item = next(x for x in listed if x["schedule_id"] == sid)
            assert "ghp_1234567890" not in item["goal"]
            assert "[REDACTED]" in item["goal"]

            # Delete guard blocks open tasks on watch:<id> / owner_thread_key.
            w = await storage.ledger.create_watch(
                owner_thread_key="web:owner_busy",
                name="busy watch " + ("sk-" + "1234567890abcdef1234"),
                goal="g",
                state="paused",
            )
            await storage.ledger.ensure_thread(f"watch:{w.watch_id}", "cron")
            tid = f"open_{w.watch_id}"
            await storage.ledger._run_write(
                lambda conn: conn.execute(
                    "INSERT INTO tasks(task_id, session_id, thread_key, "
                    "kind, specialist, depth, status, prompt, created_at, "
                    "updated_at, watch_id) VALUES (?, 's', ?, 'ingress', "
                    "'main', 0, 'running', 'p', '2026-12-13T00:00:00Z', "
                    "'2026-12-13T00:00:00Z', ?)",
                    (tid, f"watch:{w.watch_id}", w.watch_id),
                )
            )
            refused = await client.delete(f"/api/watches/{w.watch_id}")
            assert refused.status_code == 409
            wire = watch_wire_dict(w)
            assert "sk-1234567890" not in wire["name"]

            # Budget exhaustion -> need_decision -> add_budget recovery.
            wb = await storage.ledger.create_watch(
                owner_thread_key="web:b",
                name="budget watch",
                goal="g",
                wake_spec={"interval_sec": 600},
                token_budget=10,
            )
            await storage.ledger._run_write(
                lambda conn: conn.execute(
                    "UPDATE watches SET tokens_used = 50 WHERE watch_id = ?",
                    (wb.watch_id,),
                )
            )
            blocked_wake = await storage.ledger.try_wake_watch(
                wb.watch_id, "timer", "go"
            )
            assert blocked_wake is None
            after_b = await storage.ledger.get_watch(wb.watch_id)
            assert after_b is not None and after_b.state == "need_decision"
            rec_res = await client.post(
                f"/api/watches/{wb.watch_id}/control",
                json={
                    "action": "add_budget",
                    "add_token_budget": 100000,
                },
            )
            assert rec_res.status_code == 200, rec_res.text
            await sched.drain()
            recovered = await storage.ledger.get_watch(wb.watch_id)
            assert recovered is not None
            assert recovered.state in ("active", "sleeping", "waiting_event")

            # Pause stops the running watch-thread task (no orphan running).
            started = asyncio.Event()

            class _SlowProvider:
                async def complete(
                    self,
                    request: Any,
                    *,
                    attempt: int,
                    cancel: asyncio.Event,
                ) -> Any:
                    started.set()
                    await asyncio.sleep(30)
                    return ModelResponse(
                        content="late", finish_reason=FinishReason.STOP
                    )

            slow_sched = NikaScheduler(
                make_scheduler_deps(
                    storage, _SlowProvider(), NikaToolRuntime()
                )
            )
            slow_runner = WatchRunner(storage.ledger, slow_sched)
            wp = await storage.ledger.create_watch(
                owner_thread_key="web:p",
                name="pausable",
                goal="g",
                wake_spec={"interval_sec": 600},
            )
            tp = await slow_runner.wake_now(wp.watch_id, "timer")
            assert tp is not None
            await asyncio.wait_for(started.wait(), timeout=5)
            stopped = await slow_runner.control_watch(wp.watch_id, "pause")
            assert stopped is not None and stopped.state == "paused"
            await asyncio.wait_for(
                slow_sched._runs.wait_settled(tp.task_id), timeout=5
            )
            t_after = await storage.ledger.get_task(tp.task_id)
            assert t_after is not None
            assert t_after.status in (
                TaskStatus.INTERRUPTED,
                TaskStatus.FAILED,
            )
            await slow_sched.close()
    finally:
        await sched.close()
        await storage.close()


async def test_dashboard_observability_apis_filters_drilldown_and_etag(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "dash.db")
    now = datetime.now(UTC).replace(microsecond=0)
    today_bj = (now + timedelta(hours=8)).date()
    yesterday_bj = today_bj - timedelta(days=1)
    # 02:00 Beijing today == 18:00 UTC yesterday.
    bj_early_utc = datetime(
        today_bj.year, today_bj.month, today_bj.day, tzinfo=UTC
    ) - timedelta(hours=6)
    bj_noon_utc = bj_early_utc + timedelta(hours=6)
    prev_bj_utc = datetime(
        yesterday_bj.year,
        yesterday_bj.month,
        yesterday_bj.day,
        tzinfo=UTC,
    ) - timedelta(hours=4)

    def _seed(conn: sqlite3.Connection) -> None:
        conn.execute(
            "INSERT INTO threads(thread_key, source, workspace, updated_at) "
            "VALUES ('web:alpha', 'web', '/repo/alpha', ?), "
            "('web:beta', 'web', '/repo/beta', ?)",
            (now.isoformat(), now.isoformat()),
        )
        for tid, tk, spec, st, prompt, ts in (
            (
                "t_nd",
                "web:alpha",
                "coder",
                "need_decision",
                "Approve token " + ("sk-" + "1234567890abcdef1234"),
                (now - timedelta(minutes=12)).isoformat(),
            ),
            (
                "t_run",
                "web:beta",
                "eval",
                "running",
                "Run suite",
                (now - timedelta(minutes=3)).isoformat(),
            ),
            (
                "t_fail",
                "web:alpha",
                "coder",
                "failed",
                "Broken build",
                (now - timedelta(hours=1)).isoformat(),
            ),
        ):
            conn.execute(
                "INSERT INTO tasks(task_id, session_id, thread_key, kind, "
                "specialist, depth, status, prompt, summary, created_at, "
                "updated_at) VALUES (?, 's_' || ?, ?, 'dispatch', ?, 0, ?, "
                "?, ?, ?, ?)",
                (
                    tid,
                    tid,
                    tk,
                    spec,
                    st,
                    prompt,
                    "exit 1: compile error" if st == "failed" else "",
                    ts,
                    ts,
                ),
            )
        conn.execute(
            "INSERT INTO watches(watch_id, owner_thread_key, name, goal, "
            "step_prompt, wake_spec_json, state, consecutive_failures, "
            "created_at, updated_at) VALUES "
            "('w_bad', 'web:alpha', 'failing watch', 'g', 'p', '{}', "
            "'failed', 3, ?, ?)",
            (now.isoformat(), now.isoformat()),
        )
        usage_rows = [
            # Linked coder k3 success in /repo/alpha today (Beijing).
            (
                today_bj.isoformat(),
                bj_early_utc.strftime("%Y-%m-%d"),
                "coder",
                "gw1",
                "k3-pro",
                1000,
                200,
                600,
                0.12,
                bj_early_utc.isoformat(),
                today_bj.isoformat(),
                "web:alpha",
                "t_run_a",
                "s_a",
                "inference",
                "success",
                "",
                450.0,
                2000.0,
            ),
            # Second call same task (higher TTFT).
            (
                today_bj.isoformat(),
                bj_noon_utc.strftime("%Y-%m-%d"),
                "coder",
                "gw1",
                "k3-pro",
                2000,
                400,
                1000,
                0.24,
                bj_noon_utc.isoformat(),
                today_bj.isoformat(),
                "web:alpha",
                "t_run_a",
                "s_a",
                "inference",
                "success",
                "",
                950.0,
                4000.0,
            ),
            # Error row on beta / different model.
            (
                today_bj.isoformat(),
                bj_noon_utc.strftime("%Y-%m-%d"),
                "eval",
                "gw2",
                "claude-x",
                0,
                0,
                0,
                0.0,
                bj_noon_utc.isoformat(),
                today_bj.isoformat(),
                "web:beta",
                "t_run",
                "s_b",
                "inference",
                "error",
                "rate_limit",
                0.0,
                1500.0,
            ),
            # Hidden-in-old-dashboard specialists: wish + dreaming.
            (
                today_bj.isoformat(),
                bj_noon_utc.strftime("%Y-%m-%d"),
                "wish",
                "gw1",
                "k3-pro",
                5000,
                100,
                0,
                0.30,
                bj_noon_utc.isoformat(),
                today_bj.isoformat(),
                "web:alpha",
                "t_wish",
                "s_w",
                "inference",
                "success",
                "",
                300.0,
                900.0,
            ),
            (
                today_bj.isoformat(),
                bj_noon_utc.strftime("%Y-%m-%d"),
                "dreaming",
                "gw1",
                "k3-pro",
                8000,
                500,
                4000,
                0.40,
                bj_noon_utc.isoformat(),
                today_bj.isoformat(),
                "",
                "",
                "dreaming-extract",
                "dreaming",
                "success",
                "",
                200.0,
                800.0,
            ),
            # Unlinked row (no thread_key) in Beijing yesterday evening.
            (
                prev_bj_utc.strftime("%Y-%m-%d"),
                prev_bj_utc.strftime("%Y-%m-%d"),
                "main",
                "gw1",
                "k3-pro",
                700,
                100,
                0,
                0.05,
                prev_bj_utc.isoformat(),
                yesterday_bj.isoformat(),
                "",
                "",
                "",
                "btw",
                "success",
                "",
                100.0,
                500.0,
            ),
        ]
        conn.executemany(
            "INSERT INTO usage_stats("
            "day_utc, specialist, provider_name, model_id, "
            "input_tokens, output_tokens, cached_tokens, est_cost_usd, "
            "created_at, day_local, thread_key, task_id, session_id, "
            "purpose, status, error_kind, ttft_ms, latency_ms"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [r[1:] for r in usage_rows],
        )
        # Also insert a task for t_run_a so task title join works.
        conn.execute(
            "INSERT INTO tasks(task_id, session_id, thread_key, kind, "
            "specialist, depth, status, prompt, created_at, updated_at) "
            "VALUES ('t_run_a', 's_a', 'web:alpha', 'dispatch', 'coder', "
            "0, 'done', 'Refactor parser ghp_' || '1234567890abcdefghij', "
            "?, ?)",
            (bj_early_utc.isoformat(), bj_noon_utc.isoformat()),
        )

    await ledger._run_write(_seed)
    app = _make_app(ledger, tmp_path=tmp_path)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for path in (
                "/api/dashboard/summary",
                "/api/dashboard/usage",
                "/api/dashboard/usage/tasks",
                "/api/dashboard/usage/trace?task_id=t_run_a",
            ):
                unauth = await client.get(path)
                assert unauth.status_code == 401
            await _login(client)

            # Dynamic specialists on legacy /api/dashboard.
            dash = (
                await client.get("/api/dashboard?include_memory=0")
            ).json()
            spec_names = {s["specialist"] for s in dash["specialists"]}
            assert {"wish", "dreaming"} <= spec_names

            # Summary: Beijing today excludes yesterday evening's 0.05.
            s_res = await client.get(
                "/api/dashboard/summary?tz_offset_min=480"
            )
            assert s_res.status_code == 200
            etag = s_res.headers.get("etag")
            assert etag
            cached = await client.get(
                "/api/dashboard/summary?tz_offset_min=480",
                headers={"If-None-Match": etag},
            )
            assert cached.status_code == 304
            summary = s_res.json()
            assert summary["today"]["est_cost_usd"] == pytest.approx(1.06)
            assert summary["today"]["error_calls"] == 1
            assert summary["today"]["input_tokens"] == 16000
            assert summary["budget"]["daily_warn_usd"] > 0
            nd = summary["action_queue"]["need_decision"]
            assert len(nd) == 1
            assert nd[0]["waiting_seconds"] >= 600
            assert "sk-1234567890" not in nd[0]["title"]
            fails = summary["action_queue"]["recent_failures"]
            assert fails[0]["task_id"] == "t_fail"
            assert "compile error" in fails[0]["error_summary"]
            act = summary["action_queue"]["active"]
            assert act[0]["task_id"] == "t_run"
            assert act[0]["elapsed_seconds"] >= 120
            assert summary["abnormal_watches"][0]["watch_id"] == "w_bad"

            # Usage multi-dimensional filter + timezone boundaries.
            u_all = (
                await client.get(
                    "/api/dashboard/usage?tz_offset_min=480"
                    f"&start={yesterday_bj.isoformat()}"
                    f"&end={today_bj.isoformat()}"
                )
            ).json()
            assert len(u_all["series"]) == 2
            assert u_all["totals"]["unlinked_cost"] == pytest.approx(0.45)
            assert u_all["totals"]["error_calls"] == 1
            assert u_all["totals"]["calls"] == 5
            assert u_all["totals"]["ttft_p50"] == pytest.approx(300.0)
            assert u_all["totals"]["latency_p95"] == pytest.approx(3500.0)

            u_coder = (
                await client.get(
                    "/api/dashboard/usage?tz_offset_min=480"
                    f"&start={today_bj.isoformat()}"
                    f"&end={today_bj.isoformat()}"
                    "&models=k3-pro&specialists=coder"
                    "&workspaces=/repo/alpha&purposes=inference"
                    "&status=success&group_by=day,model,specialist,workspace"
                )
            ).json()
            assert u_coder["totals"]["input_tokens"] == 3000
            assert u_coder["totals"]["output_tokens"] == 600
            assert u_coder["totals"]["est_cost_usd"] == pytest.approx(0.36)
            assert u_coder["totals"]["error_calls"] == 0
            assert u_coder["totals"]["ttft_p50"] == pytest.approx(700.0)
            assert u_coder["totals"]["cache_hit_rate"] == pytest.approx(
                1600 / 3000, abs=1e-3
            )
            assert u_coder["rankings"]["models"][0]["model_id"] == "k3-pro"
            assert (
                u_coder["rankings"]["workspaces"][0]["workspace"]
                == "/repo/alpha"
            )

            # Top tasks ranking + redacted title.
            t_res = await client.get(
                "/api/dashboard/usage/tasks?tz_offset_min=480"
                f"&start={today_bj.isoformat()}&end={today_bj.isoformat()}"
                "&sort=cost&limit=10"
            )
            assert t_res.status_code == 200
            t_data = t_res.json()
            top = next(
                x for x in t_data["items"] if x["task_id"] == "t_run_a"
            )
            assert top["est_cost_usd"] == pytest.approx(0.36)
            assert top["calls"] == 2
            assert top["avg_ttft_ms"] == pytest.approx(700.0)
            assert "ghp_1234567890" not in top["title"]
            assert t_data["unlinked_cost"] == pytest.approx(0.40)

            # Waterfall trace drilldown by task_id and thread_key.
            tr = (
                await client.get(
                    "/api/dashboard/usage/trace?task_id=t_run_a"
                )
            ).json()
            assert len(tr["items"]) == 2
            assert tr["totals"]["est_cost_usd"] == pytest.approx(0.36)
            assert tr["items"][0]["ttft_ms"] == 450.0
            tr_th = (
                await client.get(
                    "/api/dashboard/usage/trace?thread_key=web:beta"
                )
            ).json()
            assert len(tr_th["items"]) == 1
            assert tr_th["items"][0]["error_kind"] == "rate_limit"
            bad_trace = await client.get("/api/dashboard/usage/trace")
            assert bad_trace.status_code == 400
    finally:
        await ledger.close()
