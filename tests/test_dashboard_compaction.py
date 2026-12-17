"""Dashboard Compaction analytics + Eval Case archive API and frontend tests."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from nextloop import EventType, Message, NewEvent, SurfaceOp
from nextloop.events.codec import message_to_data

from nika.im.feishu import FeishuAdapter
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from nika.web.http_compaction import (
    SQL_PRECEDING_EVENTS,
    SQL_RETAINED_BYTES,
    SQL_SESSION_EPOCHS,
    SQL_SINGLE_EPOCH,
    SQL_TURN_START,
)
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


class _NoopSched:
    _deps = type("D", (), {"memory_dir": None})()


def _msg(role: str, content: str) -> dict[str, Any]:
    return {"message": message_to_data(Message(role, content))}


async def _seed_compaction_db(db_path: Path) -> dict[str, Any]:
    ledger = NikaLedger(db_path)
    store: Any = None
    # SQLiteEventStore shares the same session_events schema as NikaLedger.
    from nextloop import SQLiteEventStore

    store = SQLiteEventStore(str(db_path))
    now = datetime.now(UTC)
    secret = "ghp_" + "A1b2C3d4E5f6G7h8"
    sids = {"v2": "sess_v2_dash", "v1": "sess_v1_dash"}
    seqs: dict[str, int] = {}

    raw = sqlite3.connect(db_path)
    raw.executemany(
        "INSERT INTO tasks(task_id, session_id, thread_key, kind, specialist, depth, "
        "status, prompt, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                "task_v2",
                sids["v2"],
                "web:card_v2",
                "ingress",
                "coder",
                0,
                "done",
                "v2 work",
                (now - timedelta(hours=2)).isoformat(),
                (now - timedelta(hours=2)).isoformat(),
            ),
            (
                "task_v1",
                sids["v1"],
                "web:card_v1",
                "ingress",
                "main",
                0,
                "done",
                "v1 work",
                (now - timedelta(hours=5)).isoformat(),
                (now - timedelta(hours=5)).isoformat(),
            ),
        ],
    )
    raw.commit()
    raw.close()

    # Session 1: manual v2 compaction with structured telemetry.
    sid1 = sids["v2"]
    epoch1, _, _ = await store.attach_writer(sid1, force=True)
    t1_iso = (now - timedelta(hours=2)).isoformat()
    drafts1 = [
        NewEvent(
            EventType.TURN_START, 1, 0, payload={"trigger": "manual_compact"}
        ),
        NewEvent(
            EventType.USER_MESSAGE,
            1,
            1,
            surface_op=SurfaceOp.APPEND,
            payload=_msg("user", f"在 /tmp/wt 工作，密钥 {secret} 请勿外泄"),
        ),
        NewEvent(
            EventType.ASSISTANT_ATTEMPT,
            1,
            1,
            attempt=1,
            payload={
                "status": "success",
                "purpose": "compaction",
                "finish_reason": "stop",
                "usage": {
                    "input_tokens": 120_000,
                    "output_tokens": 1_800,
                    "cached_input_tokens": 60_000,
                },
                "duration_ms": 9000.0,
            },
        ),
        NewEvent(
            EventType.COMPACTION,
            1,
            1,
            surface_op=SurfaceOp.EPOCH,
            payload={
                "summary": f"当前在 /tmp/wt 工作，已配置 {secret}",
                "ledger": "- [C001] 禁止写主目录\n- [C002] 不要泄露密钥",
                "source_seqs": [[2, 2]],
                "trigger": "manual",
                "profile": "v2",
                "pre_tokens": 120_000,
                "post_tokens": 15_000,
                "compression_ratio": 0.875,
                "usage": {
                    "input_tokens": 120_000,
                    "output_tokens": 1_800,
                    "cached_input_tokens": 60_000,
                },
                "duration_ms": 9000.0,
                "finish_reason": "stop",
                "retry_count": 0,
                "ledger_item_count": 2,
                "prev_compaction_seq": None,
            },
        ),
        NewEvent(EventType.TURN_END, 1, 1, payload={"status": "succeeded"}),
    ]
    await store.append(sid1, epoch1, 1, drafts1)
    # Backdate occurred_at on disk only inside the temp test DB so ordering is deterministic.
    raw = sqlite3.connect(db_path)
    raw.execute(
        "UPDATE session_events SET occurred_at = ? WHERE session_id = ?",
        (t1_iso, sid1),
    )
    seqs["v2"] = int(
        raw.execute(
            "SELECT seq FROM session_events WHERE session_id = ? AND event_type = 'compaction'",
            (sid1,),
        ).fetchone()[0]
    )
    raw.commit()
    raw.close()

    # Session 2: historical auto compaction without v2 telemetry.
    sid2 = sids["v1"]
    epoch2, _, _ = await store.attach_writer(sid2, force=True)
    t2_iso = (now - timedelta(hours=5)).isoformat()
    drafts2 = [
        NewEvent(EventType.TURN_START, 4, 0, payload={}),
        NewEvent(
            EventType.USER_MESSAGE,
            4,
            1,
            surface_op=SurfaceOp.APPEND,
            payload=_msg("user", "整理一下旧会话"),
        ),
        NewEvent(
            EventType.ASSISTANT_ATTEMPT,
            4,
            3,
            attempt=1,
            payload={
                "status": "success",
                "purpose": "compaction",
                "finish_reason": "stop",
                "usage": {
                    "input_tokens": 450_000,
                    "output_tokens": 2_200,
                    "cached_input_tokens": 0,
                },
                "duration_ms": 45_000.0,
            },
        ),
        NewEvent(
            EventType.COMPACTION,
            4,
            3,
            surface_op=SurfaceOp.EPOCH,
            payload={
                "summary": "旧版自动压缩摘要：多 PR 接力中",
                "ledger": "- 不要 push 远端",
                "source_seqs": [[2, 2]],
                "retained_from_seq": 2,
            },
        ),
        NewEvent(EventType.TURN_END, 4, 3, payload={"status": "succeeded"}),
    ]
    await store.append(sid2, epoch2, 1, drafts2)
    raw = sqlite3.connect(db_path)
    raw.execute(
        "UPDATE session_events SET occurred_at = ? WHERE session_id = ?",
        (t2_iso, sid2),
    )
    seqs["v1"] = int(
        raw.execute(
            "SELECT seq FROM session_events WHERE session_id = ? AND event_type = 'compaction'",
            (sid2,),
        ).fetchone()[0]
    )
    raw.commit()
    raw.close()
    store.close()
    await ledger.close()
    return {"sids": sids, "seqs": seqs, "secret": secret}


def _make_app(db_path: Path, cases_dir: Path) -> tuple[Any, NikaLedger]:
    ledger = NikaLedger(db_path)
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=_NoopSched(),  # type: ignore[arg-type]
                allowlist=frozenset({"ou_owner"}),
            ),
            auth=auth,
            ledger=ledger,
            memory_dir=cases_dir / "no_mem",
            compaction_cases_dir=cases_dir,
        )
    )
    return app, ledger


async def test_compaction_sql_uses_session_indexes_never_scans_events(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "comp_idx.db"
    await _seed_compaction_db(db_path)
    conn = sqlite3.connect(db_path)
    try:
        indexed_queries = [
            (SQL_SESSION_EPOCHS, ("sess_v2_dash",)),
            (SQL_PRECEDING_EVENTS, ("sess_v2_dash", 5)),
            (SQL_SINGLE_EPOCH, ("sess_v2_dash", 4)),
            (SQL_RETAINED_BYTES, ("sess_v2_dash", 2, 4)),
            (SQL_TURN_START, ("sess_v2_dash", 1)),
        ]
        for sql, params in indexed_queries:
            plan = [
                str(r[3]) for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params)
            ]
            joined = " | ".join(plan)
            assert "SCAN session_events" not in joined, joined
            assert "SEARCH session_events USING" in joined, joined
        epoch_plan = " | ".join(
            str(r[3])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN " + SQL_SESSION_EPOCHS, ("sess_v2_dash",)
            )
        )
        assert "session_events_surface_idx" in epoch_plan, epoch_plan
    finally:
        conn.close()


async def test_compaction_api_auth_cache_kpis_detail_archive_and_redaction(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "comp_api.db"
    cases_dir = tmp_path / "cases_store"
    seeded = await _seed_compaction_db(db_path)
    app, ledger = _make_app(db_path, cases_dir)
    sid2 = seeded["sids"]["v2"]
    seq2 = seeded["seqs"]["v2"]
    sid1 = seeded["sids"]["v1"]
    seq1 = seeded["seqs"]["v1"]
    secret = seeded["secret"]
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for method, url in (
                ("GET", "/api/dashboard/compactions"),
                ("GET", f"/api/dashboard/compactions/detail?session_id={sid2}&seq={seq2}"),
                ("POST", "/api/dashboard/compactions/archive"),
                ("GET", "/api/dashboard/compactions/cases"),
                ("GET", "/api/dashboard/compactions/cases/download?case_id=x"),
            ):
                r = await client.request(method, url)
                assert r.status_code == 401, (method, url, r.status_code)

            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])

            statements: list[str] = []
            for conn in ledger._read_conns:
                conn.set_trace_callback(statements.append)

            r = await client.get("/api/dashboard/compactions?days=30")
            assert r.status_code == 200
            payload = r.json()
            assert len(statements) >= 2
            for sql in statements:
                if "FROM session_events" in sql:
                    assert "WHERE session_id = " in sql, sql

            # Second call within TTL must hit in-memory cache (zero SQL).
            statements.clear()
            r_cached = await client.get("/api/dashboard/compactions?days=30")
            assert r_cached.status_code == 200
            assert r_cached.json()["kpi"] == payload["kpi"]
            assert statements == []

            kpi = payload["kpi"]
            assert kpi["total_count"] == 2
            assert kpi["manual_count"] == 1
            assert kpi["auto_count"] == 1
            assert kpi["input_tokens"] == 570_000
            assert kpi["output_tokens"] == 4_000
            assert kpi["cached_input_tokens"] == 60_000
            assert kpi["archived_cases"] == 0
            assert len(payload["daily"]) == 30
            specs = {s["specialist"]: s["count"] for s in payload["specialists"]}
            assert specs == {"coder": 1, "main": 1}

            recent = payload["recent"]
            assert len(recent) == 2
            assert recent[0]["session_id"] == sid2
            assert recent[0]["trigger"] == "manual"
            assert recent[0]["thread_key"] == "web:card_v2"
            assert recent[0]["pre_tokens"] == 120_000
            assert recent[0]["post_tokens"] == 15_000
            assert recent[0]["tokens_estimated"] is False
            assert recent[0]["ledger_item_count"] == 2
            assert recent[0]["archived"] is False
            assert secret not in recent[0]["summary_preview"]
            assert "[REDACTED]" in recent[0]["summary_preview"]

            assert recent[1]["trigger"] == "auto"
            assert recent[1]["tokens_estimated"] is True
            assert recent[1]["pre_tokens"] == 450_000
            assert recent[1]["post_tokens"] > 0

            # Detail endpoint.
            det = await client.get(
                f"/api/dashboard/compactions/detail?session_id={sid2}&seq={seq2}"
            )
            assert det.status_code == 200
            detail = det.json()
            assert "[REDACTED]" in detail["summary"]
            assert secret not in detail["summary"]
            assert "[C001]" in detail["ledger"]
            assert (
                await client.get(
                    "/api/dashboard/compactions/detail?session_id=../../etc&seq=1"
                )
            ).status_code == 400
            assert (
                await client.get(
                    f"/api/dashboard/compactions/detail?session_id={sid2}&seq=999999"
                )
            ).status_code == 404

            # Archive validation + idempotency.
            assert (
                await client.post(
                    "/api/dashboard/compactions/archive",
                    json={"session_id": "../bad", "seq": seq2},
                )
            ).status_code == 400
            assert (
                await client.post(
                    "/api/dashboard/compactions/archive",
                    json={"session_id": sid2, "seq": -5},
                )
            ).status_code == 400
            assert (
                await client.post(
                    "/api/dashboard/compactions/archive",
                    json={"session_id": sid1, "seq": seq1, "notes": "第一版备注"},
                )
            ).status_code == 200

            first_arch = (
                await client.post(
                    "/api/dashboard/compactions/archive",
                    json={
                        "session_id": sid2,
                        "seq": seq2,
                        "notes": "v2 正例",
                        "tags": ["v2", "manual"],
                    },
                )
            ).json()["case"]
            second_arch = (
                await client.post(
                    "/api/dashboard/compactions/archive",
                    json={
                        "session_id": sid2,
                        "seq": seq2,
                        "notes": f"更新备注 {secret}",
                        "tags": ["v2", "updated"],
                    },
                )
            ).json()["case"]
            assert first_arch["archived_at"] == second_arch["archived_at"]
            assert "[REDACTED]" in second_arch["notes"]

            case_file = cases_dir / f"{sid2}_{seq2}.json"
            assert case_file.is_file()
            assert (cases_dir / "cases.jsonl").is_file()
            assert secret not in case_file.read_text(encoding="utf-8")
            assert secret not in (cases_dir / "index.json").read_text(encoding="utf-8")

            cases_resp = await client.get("/api/dashboard/compactions/cases")
            assert cases_resp.status_code == 200
            cases_payload = cases_resp.json()
            # Two distinct compactions archived; sid2 re-archive updated in place.
            assert len(cases_payload["cases"]) == 2
            by_id = {c["case_id"]: c for c in cases_payload["cases"]}
            assert by_id[f"{sid2}_{seq2}"]["tags"] == ["v2", "updated"]
            assert "eval_compaction.py run --cases" in cases_payload["cli_command"]

            dl = await client.get(
                f"/api/dashboard/compactions/cases/download?case_id={sid2}_{seq2}"
            )
            assert dl.status_code == 200
            assert "attachment" in dl.headers.get("content-disposition", "")
            assert secret not in dl.text
            assert (
                await client.get(
                    "/api/dashboard/compactions/cases/download?case_id=../index"
                )
            ).status_code == 400

            refreshed = (
                await client.get("/api/dashboard/compactions?days=30")
            ).json()
            assert refreshed["kpi"]["archived_cases"] == 2
            assert refreshed["recent"][0]["archived"] is True
            assert refreshed["recent"][1]["archived"] is True
    finally:
        await ledger.close()


def test_compaction_dashboard_tab_renders_kpis_xss_inert_and_archives() -> None:
    out = _run_node(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "const calls = [];\n"
        "let archived = false;\n"
        "const rec = {\n"
        "  session_id: 'sess_1', seq: 12, occurred_at: '2026-12-16T12:00:00Z',\n"
        "  specialist: 'coder', thread_key: 'web:t1', trigger: 'manual', profile: 'v2',\n"
        "  pre_tokens: 458000, post_tokens: 18000, compression_ratio: 0.96,\n"
        "  input_tokens: 458000, output_tokens: 1800, cached_input_tokens: 12000,\n"
        "  duration_ms: 47000, ledger_item_count: 6, archived: false,\n"
        "  summary_preview: '<img src=x onerror=alert(1)> 处理 wave3',\n"
        "};\n"
        "const compPayload = () => ({\n"
        "  days: 14,\n"
        "  kpi: { total_count: 1, manual_count: 1, auto_count: 0, input_tokens: 458000, output_tokens: 1800, cached_input_tokens: 12000, cache_hit_rate: 0.026, avg_duration_ms: 47000, avg_compression_ratio: 0.96, archived_cases: archived ? 1 : 0 },\n"
        "  daily: [{day:'2026-12-16', input_tokens:458000, output_tokens:1800, cached_input_tokens:12000, count:1}],\n"
        "  specialists: [{specialist:'coder', count:1, input_tokens:458000, output_tokens:1800}],\n"
        "  recent: [{...rec, archived}],\n"
        "});\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  setMobilePage: () => {},\n"
        "  api: async (url, opt) => {\n"
        "    calls.push({url, method: opt?.method || 'GET', body: opt?.body || ''});\n"
        "    if (url.startsWith('/api/dashboard/compactions/archive')) {\n"
        "      archived = true;\n"
        "      return { ok: true, status: 200, json: async () => ({ ok: true, case: { case_id: 'sess_1_12' } }) };\n"
        "    }\n"
        "    if (url.startsWith('/api/dashboard/compactions/cases')) {\n"
        "      return { ok: true, status: 200, json: async () => ({ cases: archived ? [{ case_id: 'sess_1_12', session_id: 'sess_1', seq: 12, archived_at: '2026-12-16T12:05:00Z', notes: '<script>alert(2)</script> 正例', tags: ['v2'], size_bytes: 4500000 }] : [], cli_command: 'python scripts/eval_compaction.py run --cases /tmp/cases.jsonl' }) };\n"
        "    }\n"
        "    if (url.startsWith('/api/dashboard/compactions')) {\n"
        "      return { ok: true, status: 200, json: async () => compPayload() };\n"
        "    }\n"
        "    if (url === '/api/watches') {\n"
        "      return { ok: true, status: 200, json: async () => ({ watches: [] }) };\n"
        "    }\n"
        "    return { ok: true, status: 200, json: async () => ({ overview: {}, usage_daily: [], specialists: [] }) };\n"
        "  },\n"
        "});\n"
        "dash.open();\n"
        "await new Promise((r) => setTimeout(r, 25));\n"
        "dash.switchTab('compactions');\n"
        "await new Promise((r) => setTimeout(r, 25));\n"
        "const body = fakeDoc.getElementById('dashboardBody');\n"
        "const kpiValues = body.querySelectorAll('.dash-kpi-value').map((n) => n.textContent);\n"
        "const archiveBtn = body.querySelectorAll('.dash-comp-archive')[0];\n"
        "const compItem = body.querySelectorAll('.dash-comp-item')[0];\n"
        "const previewText = compItem.querySelectorAll('.dash-compact-sub')[0].textContent;\n"
        "const previewHtml = compItem.querySelectorAll('.dash-compact-sub')[0].innerHTML;\n"
        "await archiveBtn.onclick({ preventDefault() {}, stopPropagation() {} });\n"
        "const noteInput = body.querySelectorAll('.dash-comp-note-input')[0];\n"
        "noteInput.value = '保留在途 task_id';\n"
        "const confirmBtn = body.querySelectorAll('button').find((b) => b.textContent === '确认收录');\n"
        "await confirmBtn.onclick();\n"
        "await new Promise((r) => setTimeout(r, 25));\n"
        "const bodyAfter = fakeDoc.getElementById('dashboardBody');\n"
        "const afterBtnText = bodyAfter.querySelectorAll('.dash-comp-archive')[0].textContent;\n"
        "const caseNotesHtml = bodyAfter.querySelectorAll('.dash-comp-case-row')[0].innerHTML;\n"
        "const caseNotesText = bodyAfter.querySelectorAll('.dash-comp-case-row')[0].textContent;\n"
        "clearInterval(dash.timer);\n"
        "process.stdout.write(JSON.stringify({ kpiValues, previewText, previewHtml, afterBtnText, caseNotesHtml, caseNotesText, calls }));"
    )
    assert out["kpiValues"][0] == "1"
    assert "458k" in out["kpiValues"][1]
    assert "<img" not in out["previewHtml"]
    assert "<img src=x" in out["previewText"]
    assert out["afterBtnText"] == "已收录"
    assert "<script>" not in out["caseNotesHtml"]
    assert "<script>alert(2)</script>" in out["caseNotesText"]
    archive_calls = [
        c
        for c in out["calls"]
        if c["url"] == "/api/dashboard/compactions/archive"
    ]
    assert len(archive_calls) == 1
    assert json.loads(archive_calls[0]["body"]) == {
        "session_id": "sess_1",
        "seq": 12,
        "notes": "保留在途 task_id",
    }


def test_compaction_daily_chart_svg_handles_empty_and_rich() -> None:
    out = _run_node(
        f"import * as C from '{_STATIC}dashboard_charts.js';\n"
        "const empty = C.renderCompactionDailyChart([]);\n"
        "const rich = C.renderCompactionDailyChart([\n"
        "  {day:'2026-12-15', input_tokens:120000, output_tokens:1500, cached_input_tokens:5000, count:1},\n"
        "  {day:'2026-12-16', input_tokens:450000, output_tokens:2200, cached_input_tokens:0, count:2},\n"
        "]);\n"
        "process.stdout.write(JSON.stringify({ emptyOk: empty.startsWith('<svg'), richOk: rich.startsWith('<svg') && !/NaN|Infinity/.test(rich), hits: (rich.match(/dash-hit/g) || []).length }));"
    )
    assert out == {"emptyOk": True, "richOk": True, "hits": 2}


async def test_fork_inherited_compactions_deduped_by_event_id(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "fork_dedup.db"
    cases_dir = tmp_path / "cases"
    now = datetime.now(UTC)
    init_ledger = NikaLedger(db_path)
    await init_ledger.close()
    from nextloop import SQLiteEventStore

    store = SQLiteEventStore(str(db_path))
    shared_eid = "evt_shared_pre_fork_compaction"
    for sid, updated in (
        ("sess_orig", (now - timedelta(hours=10)).isoformat()),
        ("sess_fork", (now - timedelta(hours=1)).isoformat()),
    ):
        epoch, _, _ = await store.attach_writer(sid, force=True)
        # fork_ops copies pre-fork events with fresh event_ids (globally UNIQUE)
        # while preserving seq, occurred_at, and payload verbatim.
        await store.append(
            sid,
            epoch,
            1,
            [
                NewEvent(
                    EventType.TURN_START,
                    1,
                    0,
                    payload={},
                    event_id=f"evt_turn_{sid}",
                ),
                NewEvent(
                    EventType.ASSISTANT_ATTEMPT,
                    1,
                    1,
                    attempt=1,
                    payload={
                        "status": "success",
                        "purpose": "compaction",
                        "usage": {
                            "input_tokens": 567_438,
                            "output_tokens": 3_466,
                            "cached_input_tokens": 0,
                        },
                        "duration_ms": 40000.0,
                    },
                    event_id=f"evt_att_{sid}",
                ),
                NewEvent(
                    EventType.COMPACTION,
                    1,
                    1,
                    surface_op=SurfaceOp.EPOCH,
                    payload={
                        "summary": "fork 前共享的压缩摘要",
                        "ledger": "- 不要 push",
                        "source_seqs": [[1, 1]],
                    },
                    event_id=f"{shared_eid}_{sid}",
                ),
                NewEvent(
                    EventType.TURN_END,
                    1,
                    1,
                    payload={"status": "succeeded"},
                    event_id=f"evt_end_{sid}",
                ),
            ],
        )
        shared_time = (now - timedelta(hours=12)).isoformat()
        raw = sqlite3.connect(db_path)
        raw.execute(
            "UPDATE session_events SET occurred_at = ? WHERE session_id = ? AND turn = 1",
            (shared_time, sid),
        )
        raw.execute(
            "UPDATE session_events SET occurred_at = ? WHERE session_id = ? AND turn = 2",
            (updated, sid),
        )
        raw.commit()
        raw.close()

    # Add one post-fork compaction unique to sess_fork.
    epoch, seq, _ = await store.attach_writer("sess_fork", force=True)
    await store.append(
        "sess_fork",
        epoch,
        seq + 1,
        [
            NewEvent(EventType.TURN_START, 2, 0, payload={}),
            NewEvent(
                EventType.ASSISTANT_ATTEMPT,
                2,
                1,
                attempt=1,
                payload={
                    "status": "success",
                    "purpose": "compaction",
                    "usage": {
                        "input_tokens": 200_000,
                        "output_tokens": 1_000,
                        "cached_input_tokens": 0,
                    },
                    "duration_ms": 20000.0,
                },
            ),
            NewEvent(
                EventType.COMPACTION,
                2,
                1,
                surface_op=SurfaceOp.EPOCH,
                payload={
                    "summary": "fork 后独立压缩摘要",
                    "ledger": "- 不要 push",
                    "source_seqs": [[2, 2]],
                },
                event_id="evt_fork_only_compaction",
            ),
            NewEvent(EventType.TURN_END, 2, 1, payload={"status": "succeeded"}),
        ],
    )
    store.close()
    raw = sqlite3.connect(db_path)
    raw.executemany(
        "INSERT INTO tasks(task_id, session_id, thread_key, kind, specialist, depth, "
        "status, prompt, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                "task_orig",
                "sess_orig",
                "web:orig",
                "ingress",
                "coder",
                0,
                "done",
                "orig",
                (now - timedelta(hours=10)).isoformat(),
                (now - timedelta(hours=10)).isoformat(),
            ),
            (
                "task_fork",
                "sess_fork",
                "web:fork",
                "ingress",
                "coder",
                0,
                "done",
                "fork",
                (now - timedelta(hours=1)).isoformat(),
                (now - timedelta(hours=1)).isoformat(),
            ),
        ],
    )
    raw.execute(
        "UPDATE session_events SET occurred_at = ? WHERE session_id = 'sess_fork' AND turn = 2",
        ((now - timedelta(hours=1)).isoformat(),),
    )
    raw.commit()
    raw.close()

    app, ledger = _make_app(db_path, cases_dir)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])
            data = (
                await client.get("/api/dashboard/compactions?days=30")
            ).json()
            assert data["kpi"]["total_count"] == 2
            assert data["kpi"]["input_tokens"] == 767_438
            shared = [
                r
                for r in data["recent"]
                if r["summary_preview"] == "fork 前共享的压缩摘要"
            ]
            assert len(shared) == 1
            assert shared[0]["session_id"] == "sess_fork"
    finally:
        await ledger.close()


async def test_archive_body_cap_ratio_fallback_and_offloop_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    import nika.web.http_compaction as hc

    db_path = tmp_path / "hardening.db"
    cases_dir = tmp_path / "cases"
    seeded = await _seed_compaction_db(db_path)
    sid2 = seeded["sids"]["v2"]
    seq2 = seeded["seqs"]["v2"]

    # Inject bugged pre/post tokens (post >= pre, ratio 0) like the pre-fix core.
    raw = sqlite3.connect(db_path)
    row = raw.execute(
        "SELECT payload_json FROM session_events WHERE session_id = ? AND seq = ?",
        (sid2, seq2),
    ).fetchone()
    bad_payload = json.loads(row[0])
    bad_payload["pre_tokens"] = 772_562
    bad_payload["post_tokens"] = 772_578
    bad_payload["compression_ratio"] = 0.0
    raw.execute(
        "UPDATE session_events SET payload_json = ? WHERE session_id = ? AND seq = ?",
        (json.dumps(bad_payload, ensure_ascii=False), sid2, seq2),
    )
    raw.commit()
    raw.close()

    thread_names: list[str] = []
    orig_fn = hc._read_and_redact

    def _spy_read_and_redact(path: Path) -> bytes:
        thread_names.append(threading.current_thread().name)
        return orig_fn(path)

    monkeypatch.setattr(hc, "_read_and_redact", _spy_read_and_redact)
    app, ledger = _make_app(db_path, cases_dir)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])

            too_big = await client.post(
                "/api/dashboard/compactions/archive",
                json={"session_id": sid2, "seq": seq2, "notes": "x" * 70_000},
            )
            assert too_big.status_code == 413
            assert too_big.json()["error"] == "payload_too_large"

            data = (
                await client.get("/api/dashboard/compactions?days=30")
            ).json()
            rec = next(r for r in data["recent"] if r["session_id"] == sid2)
            assert rec["tokens_estimated"] is True
            assert rec["post_tokens"] < rec["pre_tokens"]
            assert rec["compression_ratio"] > 0.5

            arch = await client.post(
                "/api/dashboard/compactions/archive",
                json={"session_id": sid2, "seq": seq2, "notes": "ok"},
            )
            assert arch.status_code == 200
            dl = await client.get(
                f"/api/dashboard/compactions/cases/download?case_id={sid2}_{seq2}"
            )
            assert dl.status_code == 200
            assert thread_names
            assert all("MainThread" not in name for name in thread_names)
    finally:
        await ledger.close()


def test_compaction_api_lazy_loaded_only_when_tab_opened() -> None:
    out = _run_node(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "const urls = [];\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  setMobilePage: () => {},\n"
        "  api: async (url) => {\n"
        "    urls.push(url);\n"
        "    if (url.startsWith('/api/dashboard/compactions/cases')) {\n"
        "      return { ok: true, status: 200, json: async () => ({ cases: [], cli_command: '' }) };\n"
        "    }\n"
        "    if (url.startsWith('/api/dashboard/compactions')) {\n"
        "      return { ok: true, status: 200, json: async () => ({ kpi: { total_count: 0 }, daily: [], specialists: [], recent: [] }) };\n"
        "    }\n"
        "    if (url === '/api/watches') {\n"
        "      return { ok: true, status: 200, json: async () => ({ watches: [] }) };\n"
        "    }\n"
        "    return { ok: true, status: 200, json: async () => ({ overview: {}, usage_daily: [], specialists: [] }) };\n"
        "  },\n"
        "});\n"
        "dash.open();\n"
        "await new Promise((r) => setTimeout(r, 25));\n"
        "const beforeTab = urls.filter((u) => u.includes('/compactions')).length;\n"
        "dash.switchTab('compactions');\n"
        "await new Promise((r) => setTimeout(r, 25));\n"
        "dash.renderBody({ quiet: true });\n"
        "await new Promise((r) => setTimeout(r, 25));\n"
        "const afterTab = urls.filter((u) => u.includes('/compactions')).length;\n"
        "clearInterval(dash.timer);\n"
        "process.stdout.write(JSON.stringify({ beforeTab, afterTab }));"
    )
    assert out == {"beforeTab": 0, "afterTab": 2}


def test_compaction_lazy_load_queues_reload_when_days_change_or_force_inflight() -> None:
    # Reload-on-invalidation only fires while the dashboard is open.
    out = _run_node(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "const resolvers = [];\n"
        "const requested = [];\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  api: (url) => {\n"
        "    if (url.startsWith('/api/dashboard/compactions/cases')) {\n"
        "      return Promise.resolve({ ok: true, status: 200, json: async () => ({ cases: [], cli_command: '' }) });\n"
        "    }\n"
        "    if (url.startsWith('/api/dashboard/compactions')) {\n"
        "      const days = new URL(url, 'http://x').searchParams.get('days');\n"
        "      requested.push(days);\n"
        "      return new Promise((resolve) => {\n"
        "        resolvers.push(() => resolve({ ok: true, status: 200, json: async () => ({ days: Number(days), kpi: { total_count: Number(days) }, daily: [], specialists: [], recent: [] }) }));\n"
        "      });\n"
        "    }\n"
        "    return Promise.resolve({ ok: true, status: 200, json: async () => ({ overview: {}, usage_daily: [], specialists: [] }) });\n"
        "  },\n"
        "});\n"
        "dash.data = { overview: {} };\n"
        "dash.opened = true;\n"
        "dash.tab = 'compactions';\n"
        "// Scenario 1: switch days while 14-day request is in flight.\n"
        "const p1 = dash.ensureCompactionsLoaded();\n"
        "dash.days = 30;\n"
        "void dash.ensureCompactionsLoaded();\n"
        "resolvers.shift()();\n"
        "await p1;\n"
        "await new Promise((r) => setTimeout(r, 10));\n"
        "resolvers.shift()();\n"
        "await new Promise((r) => setTimeout(r, 10));\n"
        "const afterSwitch = { requested: [...requested], shown: dash.compactions?.days, loadedDays: dash.compactionsLoadedDays };\n"
        "// Scenario 2: force refresh while another request is in flight.\n"
        "const p2 = dash.ensureCompactionsLoaded({ force: true });\n"
        "void dash.ensureCompactionsLoaded({ force: true });\n"
        "resolvers.shift()();\n"
        "await p2;\n"
        "await new Promise((r) => setTimeout(r, 10));\n"
        "resolvers.shift()();\n"
        "await new Promise((r) => setTimeout(r, 10));\n"
        "process.stdout.write(JSON.stringify({ afterSwitch, totalCompCalls: requested.length, requested }));"
    )
    assert out["afterSwitch"]["shown"] == 30
    assert out["afterSwitch"]["loadedDays"] == 30
    assert out["requested"] == ["14", "30", "30", "30"]


def test_compaction_lazy_load_failure_does_not_storm_or_reload_when_closed() -> None:
    out = _run_node(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "let compCalls = 0;\n"
        "let hangNext = false;\n"
        "let pendingResolve = null;\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  api: (url) => {\n"
        "    if (url.startsWith('/api/dashboard/compactions/cases')) {\n"
        "      return Promise.resolve({ ok: true, status: 200, json: async () => ({ cases: [] }) });\n"
        "    }\n"
        "    if (url.startsWith('/api/dashboard/compactions')) {\n"
        "      compCalls += 1;\n"
        "      if (hangNext) {\n"
        "        hangNext = false;\n"
        "        return new Promise((resolve) => { pendingResolve = resolve; });\n"
        "      }\n"
        "      return Promise.resolve({ ok: false, status: 503, json: async () => ({}) });\n"
        "    }\n"
        "    return Promise.resolve({ ok: true, status: 200, json: async () => ({}) });\n"
        "  },\n"
        "});\n"
        "dash.data = { overview: {} };\n"
        "dash.opened = true;\n"
        "dash.tab = 'compactions';\n"
        "await dash.ensureCompactionsLoaded();\n"
        "await new Promise((r) => setTimeout(r, 40));\n"
        "const callsOn503 = compCalls;\n"
        "// Mid-flight invalidation followed by close() must not re-fire after close.\n"
        "hangNext = true;\n"
        "const p = dash.ensureCompactionsLoaded({ force: true });\n"
        "void dash.ensureCompactionsLoaded({ force: true });\n"
        "dash.opened = false;\n"
        "pendingResolve({ ok: true, status: 200, json: async () => ({ kpi: {}, recent: [] }) });\n"
        "await p;\n"
        "await new Promise((r) => setTimeout(r, 30));\n"
        "process.stdout.write(JSON.stringify({ callsOn503, callsAfterClose: compCalls }));"
    )
    assert out == {"callsOn503": 1, "callsAfterClose": 2}


def test_compaction_lazy_load_days_flip_back_inflight_does_not_duplicate_fetch() -> None:
    out = _run_node(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "const requested = [];\n"
        "let pendingResolve = null;\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  api: (url) => {\n"
        "    if (url.startsWith('/api/dashboard/compactions/cases')) {\n"
        "      return Promise.resolve({ ok: true, status: 200, json: async () => ({ cases: [] }) });\n"
        "    }\n"
        "    if (url.startsWith('/api/dashboard/compactions')) {\n"
        "      const days = new URL(url, 'http://x').searchParams.get('days');\n"
        "      requested.push(days);\n"
        "      return new Promise((resolve) => { pendingResolve = resolve; });\n"
        "    }\n"
        "    return Promise.resolve({ ok: true, status: 200, json: async () => ({}) });\n"
        "  },\n"
        "});\n"
        "dash.data = { overview: {} };\n"
        "dash.opened = true;\n"
        "dash.tab = 'compactions';\n"
        "const p = dash.ensureCompactionsLoaded();\n"
        "dash.days = 7;\n"
        "void dash.ensureCompactionsLoaded();\n"
        "dash.days = 14;\n"
        "void dash.ensureCompactionsLoaded();\n"
        "pendingResolve({ ok: true, status: 200, json: async () => ({ days: 14, kpi: {}, recent: [] }) });\n"
        "await p;\n"
        "await new Promise((r) => setTimeout(r, 30));\n"
        "process.stdout.write(JSON.stringify({ requested, loadedDays: dash.compactionsLoadedDays }));"
    )
    assert out == {"requested": ["14"], "loadedDays": 14}


def test_compaction_refresh_does_not_double_fetch_or_wipe_focused_note() -> None:
    out = _run_node(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "let compCalls = 0;\n"
        "let renders = 0;\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  api: (url) => {\n"
        "    if (url.startsWith('/api/dashboard/compactions/cases')) {\n"
        "      return Promise.resolve({ ok: true, status: 200, json: async () => ({ cases: [] }) });\n"
        "    }\n"
        "    if (url.startsWith('/api/dashboard/compactions')) {\n"
        "      compCalls += 1;\n"
        "      return Promise.resolve({ ok: true, status: 200, json: async () => ({ kpi: {}, daily: [], specialists: [], recent: [] }) });\n"
        "    }\n"
        "    return Promise.resolve({ ok: true, status: 200, json: async () => ({ overview: {}, usage_daily: [], specialists: [] }) });\n"
        "  },\n"
        "});\n"
        "dash.opened = true;\n"
        "dash.tab = 'compactions';\n"
        "await dash.refresh();\n"
        "await new Promise((r) => setTimeout(r, 30));\n"
        "const initialCalls = compCalls;\n"
        "const noteInput = { classList: { contains: (c) => c === 'dash-comp-note-input' } };\n"
        "dash.archiveDraftKey = 'sess_a_1';\n"
        "fakeDoc.activeElement = noteInput;\n"
        "const origRender = dash.renderCompactionsTab.bind(dash);\n"
        "dash.renderCompactionsTab = (b) => { renders += 1; return origRender(b); };\n"
        "dash.renderBody({ quiet: true });\n"
        "const rendersWhileTyping = renders;\n"
        "fakeDoc.activeElement = null;\n"
        "process.stdout.write(JSON.stringify({ initialCalls, rendersWhileTyping }));"
    )
    assert out == {"initialCalls": 1, "rendersWhileTyping": 0}


async def test_archive_preserves_cli_exports_rejects_bad_seq_and_guards_index(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "archive_guard.db"
    cases_dir = tmp_path / "cases"
    cases_dir.mkdir(parents=True)
    seeded = await _seed_compaction_db(db_path)
    sid2 = seeded["sids"]["v2"]
    seq2 = seeded["seqs"]["v2"]

    # Simulate `scripts/eval_compaction.py export --out <cases_dir>` curated bundle.
    curated = {"case_id": "C01", "session_id": "sess_curated", "pre_surface": []}
    (cases_dir / "C01.json").write_text(json.dumps(curated), encoding="utf-8")
    (cases_dir / "cases.jsonl").write_text(
        json.dumps(curated) + "\n", encoding="utf-8"
    )

    app, ledger = _make_app(db_path, cases_dir)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])

            # 1. Unicode digits and >4300-digit strings must return 400, never 500.
            for bad_seq in ("²", "①", "9" * 4400):
                r = await client.get(
                    f"/api/dashboard/compactions/detail?session_id={sid2}&seq={bad_seq}"
                )
                assert r.status_code == 400, (bad_seq[:8], r.status_code)
                r2 = await client.post(
                    "/api/dashboard/compactions/archive",
                    json={"session_id": sid2, "seq": bad_seq},
                )
                assert r2.status_code == 400, (bad_seq[:8], r2.status_code)

            # 2. Archiving with tags but empty notes still stamps metadata & keeps C01.
            r = await client.post(
                "/api/dashboard/compactions/archive",
                json={"session_id": sid2, "seq": seq2, "notes": "", "tags": ["chain"]},
            )
            assert r.status_code == 200, r.text
            bundle_ids = [
                json.loads(ln)["case_id"]
                for ln in (cases_dir / "cases.jsonl").read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            assert "C01" in bundle_ids
            assert f"{sid2}_{seq2}" in bundle_ids
            stamped = [
                json.loads(ln)
                for ln in (cases_dir / "cases.jsonl").read_text(encoding="utf-8").splitlines()
                if json.loads(ln)["case_id"] == f"{sid2}_{seq2}"
            ][0]
            assert stamped["tags"] == ["chain"]
            assert stamped["notes"] == ""

            listed = (await client.get("/api/dashboard/compactions/cases")).json()
            listed_ids = {c["case_id"] for c in listed["cases"]}
            assert "C01" in listed_ids
            assert "--out " in listed["cli_command"]

            # 3. Corrupted index.json must abort archive write instead of wiping metadata.
            idx_path = cases_dir / "index.json"
            before_bytes = idx_path.read_bytes()
            idx_path.write_text("{corrupt", encoding="utf-8")
            sid1 = seeded["sids"]["v1"]
            seq1 = seeded["seqs"]["v1"]
            r_bad = await client.post(
                "/api/dashboard/compactions/archive",
                json={"session_id": sid1, "seq": seq1},
            )
            assert r_bad.status_code == 400
            assert idx_path.read_text(encoding="utf-8") == "{corrupt"
            assert before_bytes != b""
    finally:
        await ledger.close()



async def test_multi_range_source_seqs_fallback_and_corrupt_index_no_partial_write(
    tmp_path: Path,
) -> None:
    import nika.web.http_compaction as hc

    db_path = tmp_path / "ranges.db"
    cases_dir = tmp_path / "cases"
    seeded = await _seed_compaction_db(db_path)
    sid1 = seeded["sids"]["v1"]
    seq1 = seeded["seqs"]["v1"]
    sid2 = seeded["sids"]["v2"]
    seq2 = seeded["seqs"]["v2"]

    # Simulate a legacy compaction with no attempt usage and multi-range source_seqs.
    raw = sqlite3.connect(db_path)
    raw.execute(
        "DELETE FROM session_events WHERE session_id = ? AND event_type = 'assistant/attempt'",
        (sid1,),
    )
    row = raw.execute(
        "SELECT payload_json FROM session_events WHERE session_id = ? AND seq = ?",
        (sid1, seq1),
    ).fetchone()
    pl = json.loads(row[0])
    pl["source_seqs"] = [[2, 2], [4, 40]]
    pl.pop("pre_tokens", None)
    pl.pop("post_tokens", None)
    raw.execute(
        "UPDATE session_events SET payload_json = ? WHERE session_id = ? AND seq = ?",
        (json.dumps(pl), sid1, seq1),
    )
    raw.commit()
    raw.close()

    app, ledger = _make_app(db_path, cases_dir)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])
            r = await client.get("/api/dashboard/compactions?days=30")
            assert r.status_code == 200, r.text
            det = await client.get(
                f"/api/dashboard/compactions/detail?session_id={sid1}&seq={seq1}"
            )
            assert det.status_code == 200, det.text

            # Corrupt index must not create/overwrite the case JSON file either.
            cases_dir.mkdir(parents=True, exist_ok=True)
            (cases_dir / "index.json").write_text("{bad", encoding="utf-8")
            r_bad = await client.post(
                "/api/dashboard/compactions/archive",
                json={"session_id": sid2, "seq": seq2},
            )
            assert r_bad.status_code == 400
            assert not (cases_dir / f"{sid2}_{seq2}.json").exists()
    finally:
        await ledger.close()

    assert hc._estimate_source_tokens([[2, 2], [4, 40]]) == 39 * 256
    assert hc._estimate_source_tokens([[2, 50]]) == 49 * 256
    assert hc._estimate_source_tokens([10, 20]) == 11 * 256
    assert hc._estimate_source_tokens([[True, 5]]) == 0



def test_compaction_archive_opens_details_and_detail_errors_are_not_cached() -> None:
    out = _run_node(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "let detailCalls = 0;\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  api: (url) => {\n"
        "    if (url.includes('/detail')) {\n"
        "      detailCalls += 1;\n"
        "      return Promise.resolve({ ok: false, status: 503, json: async () => ({}) });\n"
        "    }\n"
        "    return Promise.resolve({ ok: true, status: 200, json: async () => ({ cases: [] }) });\n"
        "  },\n"
        "});\n"
        "dash.data = { overview: {} };\n"
        "dash.opened = true;\n"
        "dash.tab = 'compactions';\n"
        "dash.compactions = { kpi: {}, daily: [], specialists: [], recent: [{ session_id: 'sess_a', seq: 7, occurred_at: '2026-01-01T00:00:00Z', specialist: 'coder', trigger: 'auto', pre_tokens: 1000, post_tokens: 100, compression_ratio: 0.9, duration_ms: 100, ledger_item_count: 1, summary_preview: 'x', archived: false }] };\n"
        "dash.compactionsLoadedDays = dash.days;\n"
        "const rec = dash.compactions.recent[0];\n"
        "dash.detailState.set('comp_sess_a_7', false);\n"
        "dash.archiveDraftKey = 'sess_a_7';\n"
        "dash.renderBody({ quiet: true });\n"
        "// Simulate clicking the archive button when the row is collapsed.\n"
        "dash.archiveDraftKey = '';\n"
        "const btnHandlerRow = dash.compactionRow(rec);\n"
        "const summaryBtn = btnHandlerRow.querySelectorAll('button')[0];\n"
        "summaryBtn.onclick({ preventDefault() {}, stopPropagation() {} });\n"
        "const openedForDraft = dash.detailState.get('comp_sess_a_7');\n"
        "// Failed detail fetch must not poison the cache.\n"
        "const box = { children: [], replaceChildren(...n) { this.children = n; }, appendChild(n) { this.children.push(n); }, closest: () => null };\n"
        "await dash.loadCompactionDetail(rec, box);\n"
        "await dash.loadCompactionDetail(rec, box);\n"
        "process.stdout.write(JSON.stringify({ openedForDraft, detailCalls, cached: dash.compactionDetailCache.has('sess_a_7') }));"
    )
    assert out == {"openedForDraft": True, "detailCalls": 2, "cached": False}



def test_compaction_archive_draft_survives_blur_and_rerender() -> None:
    out = _run_node(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  api: async () => ({ ok: false, status: 503, json: async () => ({}) }),\n"
        "});\n"
        "dash.data = { overview: {} };\n"
        "dash.opened = true;\n"
        "dash.tab = 'compactions';\n"
        "const rec = { session_id: 'sess_a', seq: 7, occurred_at: '2026-01-01T00:00:00Z', specialist: 'coder', trigger: 'auto', pre_tokens: 1000, post_tokens: 100, compression_ratio: 0.9, duration_ms: 100, ledger_item_count: 1, summary_preview: 'x', archived: false };\n"
        "dash.compactions = { kpi: {}, daily: [], specialists: [], recent: [rec] };\n"
        "dash.compactionsLoadedDays = dash.days;\n"
        "dash.archiveDraftKey = 'sess_a_7';\n"
        "dash.renderBody({ quiet: true });\n"
        "const body = fakeDoc.getElementById('dashboardBody');\n"
        "const input = body.querySelector('.dash-comp-note-input');\n"
        "input.value = '保留在途 task_abc';\n"
        "input.oninput();\n"
        "// Focus moves to the confirm button inside the form, then a non-quiet re-render happens.\n"
        "const okBtn = { closest: () => null };\n"
        "fakeDoc.activeElement = okBtn;\n"
        "dash.renderBody({ quiet: false });\n"
        "const input2 = fakeDoc.getElementById('dashboardBody').querySelector('.dash-comp-note-input');\n"
        "const kept = input2.value;\n"
        "// Failed submit surfaces a persistent error and re-enables controls.\n"
        "const status = { textContent: '' };\n"
        "await dash.submitCompactionArchive(rec, input2, status, () => {});\n"
        "dash.renderBody({ quiet: true });\n"
        "const input3 = fakeDoc.getElementById('dashboardBody').querySelector('.dash-comp-note-input');\n"
        "process.stdout.write(JSON.stringify({ kept, keptAfterError: input3.value, err: dash.archiveError, disabled: input3.disabled }));"
    )
    assert out == {
        "kept": "保留在途 task_abc",
        "keptAfterError": "保留在途 task_abc",
        "err": "收录失败，请重试",
        "disabled": False,
    }



def test_compaction_archive_inflight_rerender_then_failure_recovers_form() -> None:
    out = _run_node(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "let rejectPost;\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  api: (url, opt) => {\n"
        "    if (url.includes('/archive')) {\n"
        "      return new Promise((_, reject) => { rejectPost = reject; });\n"
        "    }\n"
        "    return Promise.resolve({ ok: true, status: 200, json: async () => ({ cases: [] }) });\n"
        "  },\n"
        "});\n"
        "dash.data = { overview: {} };\n"
        "dash.opened = true;\n"
        "dash.tab = 'compactions';\n"
        "const rec = { session_id: 'sess_a', seq: 7, occurred_at: '2026-01-01T00:00:00Z', specialist: 'coder', trigger: 'auto', pre_tokens: 1000, post_tokens: 100, compression_ratio: 0.9, duration_ms: 100, ledger_item_count: 1, summary_preview: 'x', archived: false };\n"
        "dash.compactions = { kpi: {}, daily: [], specialists: [], recent: [rec] };\n"
        "dash.compactionsLoadedDays = dash.days;\n"
        "dash.archiveDraftKey = 'sess_a_7';\n"
        "dash.archiveDraftText = 'note';\n"
        "dash.renderBody({ quiet: true });\n"
        "const input = fakeDoc.getElementById('dashboardBody').querySelector('.dash-comp-note-input');\n"
        "const status = { textContent: '' };\n"
        "const p = dash.submitCompactionArchive(rec, input, status, () => {});\n"
        "// A NON-quiet render (e.g. tab re-entry or manual refresh) swaps the DOM mid-flight.\n"
        "dash.renderBody({ quiet: false });\n"
        "rejectPost(new Error('network'));\n"
        "await p;\n"
        "const liveInput = fakeDoc.getElementById('dashboardBody').querySelector('.dash-comp-note-input');\n"
        "const liveFormText = liveInput.parentNode.textContent;\n"
        "process.stdout.write(JSON.stringify({ disabled: liveInput.disabled, value: liveInput.value, hasError: liveFormText.includes('收录失败') }));"
    )
    assert out == {"disabled": False, "value": "note", "hasError": True}



def test_compaction_archive_draft_forces_details_open_and_restores_controls_on_error() -> None:
    out = _run_node(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  api: async () => ({ ok: false, status: 500, json: async () => ({}) }),\n"
        "});\n"
        "dash.data = { overview: {} };\n"
        "dash.opened = true;\n"
        "dash.tab = 'compactions';\n"
        "const rec = { session_id: 'sess_a', seq: 7, occurred_at: '2026-01-01T00:00:00Z', specialist: 'coder', trigger: 'auto', pre_tokens: 1000, post_tokens: 100, compression_ratio: 0.9, duration_ms: 100, ledger_item_count: 1, summary_preview: 'x', archived: false };\n"
        "dash.compactions = { kpi: {}, daily: [], specialists: [], recent: [rec] };\n"
        "dash.compactionsLoadedDays = dash.days;\n"
        "dash.detailState.set('comp_sess_a_7', false);\n"
        "dash.archiveDraftKey = 'sess_a_7';\n"
        "const row = dash.compactionRow(rec);\n"
        "const rowOpen = Boolean(row.open);\n"
        "const form = dash.el('div', 'dash-comp-archive-form');\n"
        "const input = dash.el('input', 'input dash-comp-note-input');\n"
        "const okBtn = dash.el('button', 'btn', '确认');\n"
        "form.append(input, okBtn);\n"
        "const status = { textContent: '' };\n"
        "const p = dash.submitCompactionArchive(rec, input, status, () => {});\n"
        "fakeDoc.activeElement = okBtn;\n"
        "await p;\n"
        "process.stdout.write(JSON.stringify({ rowOpen, inputDisabled: input.disabled, btnDisabled: okBtn.disabled }));"
    )
    assert out == {"rowOpen": True, "inputDisabled": False, "btnDisabled": False}



def test_compaction_archive_success_with_malformed_refresh_json_not_misreported() -> None:
    out = _run_node(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  api: async (url) => {\n"
        "    if (url.includes('/archive')) {\n"
        "      return { ok: true, status: 200, json: async () => ({ ok: true, case: { case_id: 'sess_a_7' } }) };\n"
        "    }\n"
        "    return { ok: true, status: 200, json: async () => { throw new Error('bad json'); } };\n"
        "  },\n"
        "});\n"
        "dash.data = { overview: {} };\n"
        "dash.opened = true;\n"
        "dash.tab = 'compactions';\n"
        "const rec = { session_id: 'sess_a', seq: 7, occurred_at: '2026-01-01T00:00:00Z', specialist: 'coder', trigger: 'auto', pre_tokens: 1000, post_tokens: 100, compression_ratio: 0.9, duration_ms: 100, ledger_item_count: 1, summary_preview: 'x', archived: false };\n"
        "dash.compactions = { kpi: {}, daily: [], specialists: [], recent: [rec] };\n"
        "dash.compactionsLoadedDays = dash.days;\n"
        "dash.archiveDraftKey = 'sess_a_7';\n"
        "const form = dash.el('div', 'dash-comp-archive-form');\n"
        "const input = dash.el('input', 'input dash-comp-note-input');\n"
        "form.appendChild(input);\n"
        "const status = { textContent: '' };\n"
        "await dash.submitCompactionArchive(rec, input, status, () => { rec.archived = true; });\n"
        "process.stdout.write(JSON.stringify({ archived: rec.archived, err: dash.archiveError || '', draftKey: dash.archiveDraftKey }));"
    )
    assert out == {"archived": True, "err": "", "draftKey": ""}


async def test_compaction_inflight_summary_does_not_repopulate_cleared_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio


    db_path = tmp_path / "gen.db"
    cases_dir = tmp_path / "cases"
    seeded = await _seed_compaction_db(db_path)
    sid2 = seeded["sids"]["v2"]
    seq2 = seeded["seqs"]["v2"]
    app, ledger = _make_app(db_path, cases_dir)
    from typing import cast

    from nika.web.http_compaction import CompactionDashboardApi

    route = next(r for r in app.routes if getattr(r, "path", "") == "/api/dashboard/compactions")
    api = cast(CompactionDashboardApi, route.endpoint.__self__)
    orig_build = api._build_summary
    entered = asyncio.Event()

    def _slow_build(conn: Any, days: int) -> dict[str, Any]:
        payload: dict[str, Any] = orig_build(conn, days)
        entered.set()
        return payload

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])
            monkeypatch.setattr(api, "_build_summary", _slow_build)
            first = asyncio.create_task(client.get("/api/dashboard/compactions?days=30"))
            await entered.wait()
            r = await client.post(
                "/api/dashboard/compactions/archive",
                json={"session_id": sid2, "seq": seq2},
            )
            assert r.status_code == 200
            r1 = await first
            assert r1.status_code == 200
            assert api._cache == {}, "stale in-flight read must not refill cleared cache"
            monkeypatch.setattr(api, "_build_summary", orig_build)
            r2 = await client.get("/api/dashboard/compactions?days=30")
            assert r2.json()["kpi"]["archived_cases"] == 1
    finally:
        await ledger.close()


def test_compaction_stale_preresponse_does_not_revert_archived_state() -> None:
    js_lines = [
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';",
        "const rec = { session_id: 'sess_a', seq: 7, occurred_at: '2026-01-01T00:00:00Z', specialist: 'coder', trigger: 'auto', pre_tokens: 1000, post_tokens: 100, compression_ratio: 0.9, duration_ms: 100, ledger_item_count: 1, summary_preview: 'x', archived: false };",
        "const dash = new DashboardController(fakeDoc, {",
        "  isMobile: () => false,",
        "  api: async (url) => {",
        "    if (url.includes('/archive')) return { ok: true, status: 200, json: async () => ({ ok: true }) };",
        "    return { ok: true, status: 200, json: async () => ({ kpi: { archived_cases: 1 }, recent: [{ ...rec, archived: true }] }) };",
        "  },",
        "});",
        "dash.data = { overview: {} };",
        "dash.opened = true;",
        "dash.tab = 'compactions';",
        "dash.compactions = { kpi: { archived_cases: 1 }, daily: [], specialists: [], recent: [{ ...rec, archived: true }] };",
        "dash.compactionsLoadedDays = dash.days;",
        "dash.compactionsReqSeq = 5;",
        "dash.compactionsAppliedSeq = 4;",
        "const form = dash.el('div', 'dash-comp-archive-form');",
        "const input = dash.el('input', 'input dash-comp-note-input');",
        "form.appendChild(input);",
        "await dash.submitCompactionArchive(rec, input, { textContent: '' }, () => {});",
        "const before = dash.compactions.recent[0].archived;",
        "const staleSeq = 4;",
        "if (staleSeq >= dash.compactionsAppliedSeq) { dash.compactions = { recent: [{ ...rec, archived: false }] }; }",
        "process.stdout.write(JSON.stringify({ before, after: dash.compactions.recent[0].archived, applied: dash.compactionsAppliedSeq }));",
    ]
    out = _run_node("\n".join(js_lines) + "\n")
    assert out == {"before": True, "after": True, "applied": 6}


def test_compaction_archive_invalidates_last_inflight_request_seq() -> None:
    js_lines = [
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';",
        "const rec = { session_id: 'sess_a', seq: 7, occurred_at: '2026-01-01T00:00:00Z', specialist: 'coder', trigger: 'auto', pre_tokens: 1000, post_tokens: 100, compression_ratio: 0.9, duration_ms: 100, ledger_item_count: 1, summary_preview: 'x', archived: false };",
        "let slowResolve = null;",
        "let slowStarted = false;",
        "const dash = new DashboardController(fakeDoc, {",
        "  isMobile: () => false,",
        "  api: (url) => {",
        "    if (url.includes('/archive')) return Promise.resolve({ ok: true, status: 200, json: async () => ({ ok: true }) });",
        "    if (!slowStarted) {",
        "      slowStarted = true;",
        "      return new Promise((resolve) => { slowResolve = resolve; });",
        "    }",
        "    return Promise.resolve({ ok: true, status: 200, json: async () => ({ kpi: { archived_cases: 1 }, recent: [{ ...rec, archived: true }] }) });",
        "  },",
        "});",
        "dash.data = { overview: {} };",
        "dash.opened = true;",
        "dash.tab = 'compactions';",
        "// Pre-archive request (reqSeq=1) is in flight.",
        "const slowP = dash.ensureCompactionsLoaded({ force: true });",
        "// Archive POST happens while reqSeq=1 is still pending.",
        "const form = dash.el('div', 'dash-comp-archive-form');",
        "const input = dash.el('input', 'input dash-comp-note-input');",
        "form.appendChild(input);",
        "await dash.submitCompactionArchive(rec, input, { textContent: '' }, () => {});",
        "// Pending reload queued by the slow request fires; resolve the stale reqSeq=1 response now.",
        "slowResolve({ ok: true, status: 200, json: async () => ({ kpi: { archived_cases: 0 }, recent: [{ ...rec, archived: false }] }) });",
        "await slowP;",
        "await new Promise((r) => setTimeout(r, 30));",
        "process.stdout.write(JSON.stringify({ archived: dash.compactions.recent[0].archived, applied: dash.compactionsAppliedSeq }));",
    ]
    out = _run_node("\n".join(js_lines) + "\n")
    assert out["archived"] is True


async def test_archive_bundle_keeps_all_indexed_cases_beyond_200(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "many.db"
    cases_dir = tmp_path / "cases"
    seeded = await _seed_compaction_db(db_path)
    sid2 = seeded["sids"]["v2"]
    seq2 = seeded["seqs"]["v2"]
    cases_dir.mkdir(parents=True)
    idx_cases: dict[str, Any] = {}
    for i in range(205):
        cid = f"sess_bulk_{i}"
        (cases_dir / f"{cid}.json").write_text(
            json.dumps({"case_id": cid, "session_id": "sess_bulk", "seq": i + 1, "pre_surface": []}),
            encoding="utf-8",
        )
        idx_cases[cid] = {
            "case_id": cid,
            "session_id": "sess_bulk",
            "seq": i + 1,
            "archived_at": f"2026-01-01T00:{i // 60:02d}:{i % 60:02d}Z",
            "file_name": f"{cid}.json",
            "notes": "",
            "tags": [],
        }
    (cases_dir / "index.json").write_text(
        json.dumps({"version": 1, "cases": idx_cases}), encoding="utf-8"
    )
    app, ledger = _make_app(db_path, cases_dir)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])
            r = await client.post(
                "/api/dashboard/compactions/archive",
                json={"session_id": sid2, "seq": seq2},
            )
            assert r.status_code == 200
            ids = {
                json.loads(ln)["case_id"]
                for ln in (cases_dir / "cases.jsonl").read_text(encoding="utf-8").splitlines()
                if ln.strip()
            }
            assert "sess_bulk_0" in ids
            assert len(ids) == 206
    finally:
        await ledger.close()



async def test_dashboard_reads_inprocess_v2_auto_telemetry_and_full_calendar_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nika.core.compaction_v2 import AUTO_COMPACTION_TELEMETRY

    db_path = tmp_path / "autotel.db"
    cases_dir = tmp_path / "cases"
    seeded = await _seed_compaction_db(db_path)
    sid1 = seeded["sids"]["v1"]
    seq1 = seeded["seqs"]["v1"]
    raw = sqlite3.connect(db_path)
    turn1, step1 = raw.execute(
        "SELECT turn, step FROM session_events WHERE session_id = ? AND seq = ?",
        (sid1, seq1),
    ).fetchone()
    raw.close()
    AUTO_COMPACTION_TELEMETRY.append(
        {
            "trigger": "auto",
            "profile": "v2",
            "session_id": sid1,
            "turn": int(turn1),
            "step": int(step1),
            "pre_tokens": 456789,
            "usage": {"input_tokens": 456789, "output_tokens": 1600, "cached_input_tokens": 0},
            "duration_ms": 50100.0,
            "finish_reason": "stop",
            "retry_count": 1,
            "gate_ok": True,
        }
    )
    app, ledger = _make_app(db_path, cases_dir)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])
            r = await client.get("/api/dashboard/compactions?days=30")
            assert r.status_code == 200
            rec = next(x for x in r.json()["recent"] if x["session_id"] == sid1)
            assert rec["profile"] == "v2"
            assert rec["retry_count"] == 1
            assert rec["pre_tokens"] == 456789
    finally:
        AUTO_COMPACTION_TELEMETRY.clear()
        await ledger.close()



async def test_clear_epochs_excluded_and_auto_telemetry_matched_by_step(
    tmp_path: Path,
) -> None:
    from datetime import UTC, datetime

    from nika.core.compaction_v2 import AUTO_COMPACTION_TELEMETRY

    db_path = tmp_path / "clear_filter.db"
    cases_dir = tmp_path / "cases"
    seeded = await _seed_compaction_db(db_path)
    sid1 = seeded["sids"]["v1"]
    seq1 = seeded["seqs"]["v1"]
    raw = sqlite3.connect(db_path)
    raw.execute(
        "INSERT INTO session_events (session_id, seq, turn, step, attempt, writer_epoch, event_id, event_type, surface_op, payload_json, occurred_at, schema_version) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            sid1,
            seq1 + 10,
            99,
            1,
            0,
            2,
            "clear_evt_test_1",
            "compaction",
            "epoch",
            json.dumps({"trigger": "clear", "summary": "", "ledger": ""}),
            datetime.now(UTC).isoformat(),
            "1.1",
        ),
    )
    turn1, step1 = raw.execute(
        "SELECT turn, step FROM session_events WHERE session_id = ? AND seq = ?",
        (sid1, seq1),
    ).fetchone()
    raw.commit()
    for st, toks in ((int(step1), 111111), (int(step1) + 5, 999999)):
        AUTO_COMPACTION_TELEMETRY.append(
            {
                "trigger": "auto",
                "profile": "v2",
                "session_id": sid1,
                "turn": int(turn1),
                "step": st,
                "pre_tokens": toks,
                "usage": {"input_tokens": toks, "output_tokens": 100, "cached_input_tokens": 0},
                "duration_ms": 1000.0,
                "finish_reason": "stop",
                "retry_count": 0,
                "gate_ok": True,
            }
        )
    app, ledger = _make_app(db_path, cases_dir)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])
            r = await client.get("/api/dashboard/compactions?days=30")
            assert r.status_code == 200
            recs = r.json()["recent"]
            rec = next(x for x in recs if x["session_id"] == sid1)
            assert rec["pre_tokens"] == 111111
            assert len([x for x in recs if x["session_id"] == sid1]) == 1
            det_clear = await client.get(
                f"/api/dashboard/compactions/detail?session_id={sid1}&seq={seq1 + 10}"
            )
            assert det_clear.status_code == 404
            arch_clear = await client.post(
                "/api/dashboard/compactions/archive",
                json={"session_id": sid1, "seq": seq1 + 10},
            )
            assert arch_clear.status_code in (400, 404)
    finally:
        raw.close()
        AUTO_COMPACTION_TELEMETRY.clear()
        await ledger.close()
