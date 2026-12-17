"""Studio Dashboard (#40): lineage, indexed API proof, Node SVG/XSS, Chromium."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import socket
import sqlite3
import subprocess
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from nika.contracts import TaskStatus
from nika.core.tools import NikaToolRuntime
from nika.im.feishu import FeishuAdapter
from nika.models.models import USAGE_LINEAGE, RoutingModelProvider, UsageEvent
from nika.runtime.scheduler import NikaScheduler
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from nika.web.http_dashboard import (
    SQL_RECENT_TASKS,
    SQL_TASK_COUNTS_BY_SPECIALIST,
    SQL_TASK_STATUS_OVERVIEW,
    SQL_USAGE_BY_SPECIALIST,
    SQL_USAGE_DAILY,
    SQL_WATCH_COUNTS,
    redact_secrets,
)
from tests.support import STATIC_URI as _STATIC
from tests.support import build_ledger_store, init_git_repo, make_scheduler_deps
from tests.support import run_web_module as _run_node
from tests.support.browser import chromium_bin, spawn_chromium

SPECS = ("main", "coder", "top_talent", "doc_research", "eval")


def _seed_dashboard_db(db_path: Path) -> dict[str, int]:
    seed = NikaLedger(db_path)
    seed._executor.shutdown(wait=False)
    seed._read_executor.shutdown(wait=False)
    seed._conn.close()
    for conn in seed._read_conns:
        conn.close()
    raw = sqlite3.connect(db_path)
    now = datetime.now(UTC)
    today = now.strftime("%Y-%m-%d")
    usage_rows = []
    expected_today_in = 0
    expected_today_out = 0
    for d in range(30):
        day = (now - timedelta(days=d)).strftime("%Y-%m-%d")
        for si, spec in enumerate(SPECS):
            inp = (d + 1) * 1000 + si * 250
            outp = (d + 1) * 400 + si * 100
            cached = (d + 1) * 200
            cost = round(0.01 * (d + 1) + 0.002 * si, 6)
            if day == today:
                expected_today_in += inp
                expected_today_out += outp
            usage_rows.append(
                (day, spec, "primary", "model-x", inp, outp, cached, cost, f"{day}T12:00:00Z", None)
            )
    raw.executemany(
        "INSERT INTO usage_stats(day_utc, specialist, provider_name, model_id, "
        "input_tokens, output_tokens, cached_tokens, est_cost_usd, created_at, watch_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        usage_rows,
    )
    base = datetime(2026, 12, 1, tzinfo=UTC)
    task_rows = []
    for i in range(5000):
        spec = SPECS[i % 5]
        status = "done" if i % 7 else "failed"
        if i == 0:
            status = "running"
        ts = (base + timedelta(seconds=i)).isoformat()
        task_rows.append(
            (
                f"task_{i:05d}",
                f"sess_{i % 50}",
                f"web:t{i % 40}",
                "ingress",
                spec,
                0,
                status,
                f"Task {i} summarize progress",
                ts,
                ts,
            )
        )
    raw.executemany(
        "INSERT INTO tasks(task_id, session_id, thread_key, kind, specialist, depth, "
        "status, prompt, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        task_rows,
    )
    raw.execute(
        "INSERT INTO tasks(task_id, session_id, thread_key, kind, specialist, depth, "
        "status, prompt, created_at, updated_at) VALUES "
        "('task_nd', 's_nd', 'watch:w1', 'ingress', 'main', 0, 'need_decision', "
        "'Approve plan', '2026-12-11T01:00:00Z', '2026-12-11T01:00:00Z')"
    )
    raw.commit()
    raw.close()
    return {"today_in": expected_today_in, "today_out": expected_today_out}


async def test_usage_lineage_flows_from_turn_to_watch_tokens(
    tmp_path: Path,
) -> None:
    seen_lineage: list[tuple[str, str, str]] = []

    class _LineageProvider:
        async def complete(
            self, request: Any, *, attempt: int, cancel: asyncio.Event
        ) -> Any:
            from nextloop import FinishReason, ModelResponse

            seen_lineage.append(USAGE_LINEAGE.get())
            return ModelResponse(content="ok", finish_reason=FinishReason.STOP)

    storage = build_ledger_store(tmp_path / "lineage.db")
    sched = NikaScheduler(
        make_scheduler_deps(storage, _LineageProvider(), NikaToolRuntime())
    )
    try:
        w = await storage.ledger.create_watch(
            owner_thread_key="web:o", name="Lineage", goal="g"
        )
        task = await storage.ledger.try_wake_watch(w.watch_id, "timer", "go")
        assert task is not None
        await sched.launch_watch_task(task)
        await asyncio.wait_for(sched._runs.wait_settled(task.task_id), timeout=5)
        assert seen_lineage == [(task.thread_key, task.task_id, w.watch_id)]
        assert USAGE_LINEAGE.get() == ("", "", "")

        token = USAGE_LINEAGE.set((task.thread_key, task.task_id, w.watch_id))
        try:
            await storage.ledger.record_usage(
                UsageEvent("main", "p", "m", 1200, 300, 100, 0.05, *USAGE_LINEAGE.get())
            )
        finally:
            USAGE_LINEAGE.reset(token)
        after = await storage.ledger.get_watch(w.watch_id)
        assert after is not None and after.tokens_used == 1500
        row = storage.ledger._conn.execute(
            "SELECT watch_id FROM usage_stats WHERE watch_id = ?", (w.watch_id,)
        ).fetchone()
        assert row is not None and row[0] == w.watch_id

        # RoutingModelProvider._record_usage pulls lineage from ContextVar.
        recorded: list[UsageEvent] = []

        async def _rec(ev: UsageEvent) -> float:
            recorded.append(ev)
            return 0.0

        from nextloop import FinishReason, ModelResponse, ModelUsage

        from nika.config import ModelEntry

        rp = RoutingModelProvider(
            models={"k": ModelEntry(alias="k", provider="p", model_id="m")},
            backends={},
            usage_recorder=_rec,
        )
        tok2 = USAGE_LINEAGE.set(("web:x", "task_x", "watch_x"))
        try:
            await rp._record_usage(
                ModelEntry(alias="k", provider="p", model_id="m"),
                ModelResponse(
                    content="hi",
                    finish_reason=FinishReason.STOP,
                    usage=ModelUsage(input_tokens=10, output_tokens=5),
                ),
            )
        finally:
            USAGE_LINEAGE.reset(tok2)
        assert recorded[0].thread_key == "web:x"
        assert recorded[0].task_id == "task_x"
        assert recorded[0].watch_id == "watch_x"
    finally:
        await sched.close()
        await storage.close()


async def test_dashboard_api_aggregates_redaction_and_index_plans(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "dash.db"
    expected = await asyncio.to_thread(_seed_dashboard_db, db_path)
    ledger = NikaLedger(db_path)
    for st in ("active", "sleeping", "need_decision", "done"):
        await ledger.create_watch(
            owner_thread_key="web:o", name=st, goal="g", state=st
        )
    mem = tmp_path / "memory"
    init_git_repo(
        mem,
        {
            "MEMORY.md": "# Shared\nKey " + "sk-" + "1234567890" * 2 + "abcd\nBearer abcdefghijklmnop\n",
            "topics/a.md": "# Topic Alpha\nHello gh\n",
            "topics/b.md": "# Topic Beta\nWorld\n",
        },
    )
    (mem / "topics" / "evil.md").symlink_to("/etc/passwd")
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=_NoopSched(),  # type: ignore[arg-type]
                allowlist=frozenset({"ou_owner"})
            ),
            auth=auth,
            ledger=ledger,
            memory_dir=mem,
        )
    )
    try:
        queries = [
            (SQL_USAGE_DAILY, ("2026-01-01",)),
            (SQL_USAGE_BY_SPECIALIST, ("2026-01-01",)),
            (SQL_TASK_COUNTS_BY_SPECIALIST, ()),
            (SQL_TASK_STATUS_OVERVIEW, ()),
            (SQL_WATCH_COUNTS, ()),
            (SQL_RECENT_TASKS, ("main",)),
        ]
        for sql, params in queries:
            plan = [
                str(r[3])
                for r in ledger._conn.execute("EXPLAIN QUERY PLAN " + sql, params)
            ]
            joined = " | ".join(plan)
            assert "SCAN tasks" not in joined, joined
            assert "SCAN usage_stats" not in joined, joined
            if "usage_stats" in sql:
                assert "usage_stats_day_idx" in joined, joined
            elif "FROM tasks" in sql:
                assert "SEARCH tasks USING" in joined and "INDEX tasks_" in joined, joined

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.get("/api/dashboard")).status_code == 401
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])

            statements: list[str] = []
            for conn in ledger._read_conns:
                conn.set_trace_callback(statements.append)
            latencies: list[float] = []
            payload: dict[str, Any] = {}
            for _ in range(25):
                statements.clear()
                t0 = time.perf_counter()
                r = await client.get("/api/dashboard?days=14")
                latencies.append((time.perf_counter() - t0) * 1000)
                assert r.status_code == 200
                payload = r.json()
            real_sql = [s for s in statements if s.strip() and not s.startswith("--")]
            assert len(real_sql) <= 15, len(real_sql)
            latencies.sort()
            median = latencies[len(latencies) // 2]
            p95 = latencies[int(len(latencies) * 0.95)]
            # In-process ASGI round trips over a 5001-task ledger: local median
            # ~= 45ms / p95 ~= 56ms, so the old 80ms p95 bound had <1.5x
            # headroom. The query-count assertion above is the real N+1 guard;
            # these bounds still reject an order-of-magnitude regression
            # (e.g. per-row specialist scans cost 500ms+ at this size).
            assert median < 200, f"median={median:.2f}ms"
            assert p95 < 400, f"p95={p95:.2f}ms"

            ov = payload["overview"]
            assert ov["today_input_tokens"] == expected["today_in"]
            assert ov["today_output_tokens"] == expected["today_out"]
            assert ov["total_tasks"] == 5001
            assert ov["pending_decisions"] == 1
            assert ov["active_watches"] == 2
            assert len(payload["usage_daily"]) == 14
            assert len(payload["specialists"]) == 5
            main_spec = payload["specialists"][0]
            assert main_spec["tasks_total"] == 1001
            assert len(main_spec["recent_tasks"]) == 6
            assert len(main_spec["daily_tokens"]) == 14

            memory = payload["memory"]
            assert "sk-1234567890" not in memory["global_memory"]
            assert "[REDACTED]" in memory["global_memory"]
            slugs = {t["slug"] for t in memory["topics"]}
            assert "evil" not in slugs and {"a", "b"} <= slugs
            assert len(memory["commits"]) >= 1

            clamped = await client.get("/api/dashboard?days=999")
            assert clamped.json()["days"] == 90
    finally:
        await ledger.close()


async def test_dashboard_recent_task_titles_collapsed_truncated_and_redacted(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "titles.db"
    ledger = NikaLedger(db_path)
    secret = "sk-" + "AbCdEfGh12345678"
    prompts = [
        (
            "task_multiline",
            "/wish  深度排查\t看板布局\n第二行详情   继续\r\n"
            "第三行",
            "failed",
        ),
        (
            "task_long",
            "修复 `b094d2d0f8d1b3cc8566f27e0b01abd19fe6dbcc` 在 "
            "/root/.cache/" + "very_long_segment_" * 6 + " 下的布局溢出",
            "running",
        ),
        (
            "task_secret",
            f"部署密钥 {secret} 请立即轮换\n并检查日志",
            "need_decision",
        ),
        (
            "task_seam_uri",
            "请检查数据库连接串 postgres://adminuser:SuperSecretPass123"
            "@db.example.com:5432/app 为什么连不上，顺便看下重试配置",
            "failed",
        ),
        (
            "task_leading_ws",
            "\n" * 300 + f"排查令牌 ghp_{'a1b2c3d4' * 5} 失效原因",
            "done",
        ),
    ]
    now = datetime.now(UTC)
    for idx, (tid, prompt, status) in enumerate(prompts):
        ts = (now + timedelta(seconds=idx)).isoformat()
        await ledger._run_write(
            lambda conn, t=tid, pr=prompt, st=status, ts=ts: conn.execute(  # type: ignore[misc]
                "INSERT INTO tasks(task_id, session_id, thread_key, kind, "
                "specialist, depth, status, prompt, created_at, updated_at) "
                "VALUES (?, ?, 'web:t', 'ingress', 'main', 0, ?, ?, ?, ?)",
                (t, f"s_{t}", st, pr, ts, ts),
            )
        )
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=_NoopSched(),  # type: ignore[arg-type]
                allowlist=frozenset({"ou_owner"}),
            ),
            auth=auth,
            ledger=ledger,
            memory_dir=tmp_path / "no_mem",
        )
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])
            r = await client.get("/api/dashboard?days=14")
            assert r.status_code == 200
            recent = {
                t["task_id"]: t["title"]
                for t in r.json()["specialists"][0]["recent_tasks"]
            }
            multi = recent["task_multiline"]
            assert multi == (
                "/wish 深度排查 看板布局 第二行详情 继续 第三行"
            )
            assert "\n" not in multi and "\t" not in multi
            long_title = recent["task_long"]
            assert len(long_title) == 80
            assert long_title.endswith("…")
            sec_title = recent["task_secret"]
            assert secret not in sec_title
            assert "[REDACTED]" in sec_title
            assert "\n" not in sec_title
            seam = recent["task_seam_uri"]
            assert "SuperSecretPass123" not in seam
            assert "SuperS" not in seam
            assert "[REDACTED]" in seam
            lead = recent["task_leading_ws"]
            assert "ghp_" not in lead
            assert "[REDACTED]" in lead
    finally:
        await ledger.close()


class _NoopSched:
    _deps = type("D", (), {"memory_dir": None})()


def test_redact_secrets_covers_tokens_bearer_and_keys() -> None:
    raw = (
        ("sk-" + "1234567890abcdefgh") + " " + ("ghp_" + "1234567890abcdefghij") + " "
        "Bearer abcdefghijklmnop " + "-----BEGIN " + "RSA PRIVATE KEY-----"
    )
    out = redact_secrets(raw)
    assert "sk-123456" not in out and "gh_1234" not in out
    assert "Bearer" not in out and "PRIVATE KEY" not in out


def test_dashboard_svg_charts_handle_empty_zero_single_and_rich() -> None:
    out = _run_node(
        f"import * as C from '{_STATIC}dashboard_charts.js';\n"
        "const rich = Array.from({length: 14}, (_, i) => ({\n"
        "  day: `2026-12-${String(i + 1).padStart(2, '0')}`,\n"
        "  input_tokens: (i + 1) * 1300, output_tokens: (i % 5) * 900,\n"
        "  cached_tokens: i * 400, est_cost_usd: i * 0.12,\n"
        "}));\n"
        "const zero = [{day: '2026-12-01', input_tokens: 0, output_tokens: 0, cached_tokens: 0, est_cost_usd: 0}];\n"
        "const specs = ['main','coder','top_talent','doc_research','eval'].map((s, i) => ({\n"
        "  specialist: s, input_tokens: (i + 1) * 5000, output_tokens: i * 1000, tasks_done: i + 1,\n"
        "}));\n"
        "const samples = [\n"
        "  C.renderUsageTrendChart([]), C.renderUsageTrendChart(zero),\n"
        "  C.renderUsageTrendChart([rich[0]]), C.renderUsageTrendChart(rich),\n"
        "  C.renderSpecialistDonut([]), C.renderSpecialistDonut(specs),\n"
        "  C.renderSparkline([]), C.renderSparkline([0,0,0]), C.renderSparkline([5]),\n"
        "  C.renderSparkline([1,4,2,8,3], 'ok'),\n"
        "  C.renderCompletionRing(0, 0), C.renderCompletionRing(7, 10),\n"
        "  ...['active','sleeping','waiting_event','need_decision','done','paused','failed','planning'].map(C.renderWatchStateIcon),\n"
        "  C.renderSpecialistAvatar('coder'), C.renderCommitGraph(5),\n"
        "];\n"
        "const bad = samples.filter((s) => !s.startsWith('<svg') || /NaN|Infinity/.test(s));\n"
        "process.stdout.write(JSON.stringify({count: samples.length, bad}));"
    )
    assert out["count"] >= 20
    assert out["bad"] == []


def test_dashboard_dom_xss_inert_and_controls_wired() -> None:
    out = _run_node(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "const calls = [];\n"
        "let navigated = '';\n"
        "const overlay = fakeDoc.getElementById('dashboardOverlay');\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  setMobilePage: () => {},\n"
        "  onNavigateThread: (tk) => { navigated = tk; },\n"
        "  api: async (url, opt) => {\n"
        "    calls.push({url, method: opt?.method || 'GET', body: opt?.body || ''});\n"
        "    if (url.startsWith('/api/watches/')) {\n"
        "      return { ok: true, status: 200, json: async () => ({}) };\n"
        "    }\n"
        "    if (url === '/api/watches') {\n"
        "      return { ok: true, status: 200, json: async () => ({ watches: [{\n"
        "        watch_id: 'watch_1', name: '<img src=x onerror=alert(1)>',\n"
        "        goal: '<button onclick=alert(1)>x</button></script><script>alert(2)</script>',\n"
        "        state: 'sleeping', kind: 'watch', wake_count: 2, max_wakes: 0,\n"
        "        tokens_used: 1200, token_budget: 0, cursor: {}, work_keys: {}, standing_notes: [],\n"
        "      }] }) };\n"
        "    }\n"
        "    return { ok: true, status: 200, json: async () => ({\n"
        "      overview: { active_watches: 1, pending_decisions: 3, today_input_tokens: 100, today_output_tokens: 50, today_cost_usd: 0.1, completed_tasks: 4, total_tasks: 5, running_tasks: 1 },\n"
        "      usage_daily: [{day:'2026-12-11', input_tokens:100, output_tokens:50, cached_tokens:10, est_cost_usd:0.1}],\n"
        "      specialists: [{specialist:'main', input_tokens:100, output_tokens:50, est_cost_usd:0.1, tasks_done:4, tasks_total:5, tasks_running:1, tasks_failed:0, daily_tokens:[150], recent_tasks:[{task_id:'t1', thread_key:'web:xyz', title:'hello', status:'done', specialist:'main'}]}],\n"
        "      memory: { global_memory: '# Hi', topics: [{slug:'x', title:'<img src=x onerror=alert(1)>', content:'<img src=x onerror=alert(1)><button onclick=alert(1)>b</button><script>alert(1)</script>[ok](https://example.com)'}], commits: [{hash:'abc1234', date:'2026-12-11', subject:'init'}] },\n"
        "    }) };\n"
        "  },\n"
        "});\n"
        "const opener = fakeDoc.createElement('button');\n"
        "opener.focus();\n"
        "dash.open();\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "dash.switchTab('watches');\n"
        "const wBody = fakeDoc.getElementById('dashboardBody');\n"
        "const goalEl = wBody.querySelector('.dash-watch-goal');\n"
        "const goalHtml = goalEl.innerHTML;\n"
        "const goalText = goalEl.textContent;\n"
        "const runBtn = wBody.querySelectorAll('button').find((b) => b.textContent === '立即跑一轮');\n"
        "await runBtn.onclick();\n"
        "dash.switchTab('memory');\n"
        "const md = wBody.querySelector('.dash-mem-markdown');\n"
        "const mdHtml = md.innerHTML;\n"
        "const memTitle = wBody.querySelectorAll('.dash-mem-item-title').map((n) => n.innerHTML).join('');\n"
        "dash.handleKey({ key: 'Escape', preventDefault() {}, stopPropagation() {} });\n"
        "clearInterval(dash.timer);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  goalHtml, goalText, mdHtml, memTitle, calls, navigated,\n"
        "  closed: !dash.isOpen(), restored: fakeDoc.activeElement === opener,\n"
        "  overlayHidden: overlay.classList.contains('hidden'),\n"
        "}));"
    )
    assert "<img" not in out["goalHtml"] and "<button" not in out["goalHtml"]
    assert "<button onclick=alert(1)>" in out["goalText"]
    assert "<img" not in out["memTitle"]
    assert "<img" not in out["mdHtml"] and "<button" not in out["mdHtml"]
    assert "<script" not in out["mdHtml"]
    assert any(
        c["url"] == "/api/watches/watch_1/control"
        and json.loads(c["body"]) == {"action": "run_now"}
        for c in out["calls"]
    )
    assert out["closed"] and out["restored"] and out["overlayHidden"]


def test_dashboard_label_helpers_and_exports() -> None:
    out = _run_node(
        f"import {{ watchStateLabel, formatNextWake }} from '{_STATIC}dashboard.js';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  st: watchStateLabel('need_decision'),\n"
        "  empty: formatNextWake(''),\n"
        "}));"
    )
    assert out["st"] == "待拍板"
    assert "事件" in out["empty"]


def test_dashboard_overview_rows_paused_watch_links_and_title_cleanup() -> None:
    out = _run_node(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "const tasks = [\n"
        "  {task_id:'t1', thread_key:'web:1', title:'旧任务', status:'done', specialist:'main', created_at:'2026-12-11T01:00:00Z'},\n"
        "  {task_id:'t2', thread_key:'web:2', title:'第五条', status:'queued', specialist:'eval', created_at:'2026-12-11T02:00:00Z'},\n"
        "  {task_id:'t3', thread_key:'web:3', title:'对 `/btw` 提交\\n`b094d2d0f8d1b3cc8566f27e0b01abd19fe6dbcc`   做复测', status:'failed', specialist:'eval', created_at:'2026-12-11T03:00:00Z'},\n"
        "  {task_id:'t4', thread_key:'web:4', title:'看板 `styles.css`\\n修复', status:'running', specialist:'coder', created_at:'2026-12-11T04:00:00Z'},\n"
        "  {task_id:'t5', thread_key:'web:5', title:'审批计划', status:'need_decision', specialist:'top_talent', created_at:'2026-12-11T05:00:00Z'},\n"
        "  {task_id:'t6', thread_key:'web:6', title:'完成汇总', status:'done', specialist:'main', created_at:'2026-12-11T06:00:00Z'},\n"
        "];\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  api: async (url) => {\n"
        "    if (url === '/api/watches') {\n"
        "      return { ok: true, status: 200, json: async () => ({ watches: [\n"
        "        { watch_id: 'watch_p', name: '长盯盘_' + 'a1b2c3d4e5f6'.repeat(4), state: 'paused', kind: 'schedule', next_check_at: '2099-12-12T09:30:00Z' },\n"
        "        { watch_id: 'watch_a', name: '活动盯盘', state: 'active', kind: 'watch', next_check_at: '2099-12-12T09:30:00Z' },\n"
        "      ] }) };\n"
        "    }\n"
        "    return { ok: true, status: 200, json: async () => ({\n"
        "      overview: {}, usage_daily: [],\n"
        "      specialists: [{specialist:'main', recent_tasks: tasks}],\n"
        "      memory: {},\n"
        "    }) };\n"
        "  },\n"
        "});\n"
        "dash.open();\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "const body = fakeDoc.getElementById('dashboardBody');\n"
        "const taskRows = body.querySelectorAll('.dash-task-row');\n"
        "const watchRows = body.querySelectorAll('.dash-compact-row');\n"
        "const pausedSub = watchRows[0].querySelector('.dash-compact-sub').textContent;\n"
        "const pausedTitle = watchRows[0].querySelector('.dash-compact-title');\n"
        "const firstTitle = taskRows[3].querySelector('.dash-compact-title');\n"
        "const failedSub = taskRows[3].querySelector('.dash-compact-sub');\n"
        "const runningSub = taskRows[2].querySelector('.dash-compact-sub');\n"
        "const ndSub = taskRows[1].querySelector('.dash-compact-sub');\n"
        "const linkBtns = body.querySelectorAll('.dash-card-link');\n"
        "const hints = body.querySelectorAll('.dash-card-hint');\n"
        "const navSeq = [];\n"
        "if (linkBtns[0]) { linkBtns[0].onclick(); navSeq.push(dash.tab); }\n"
        "dash.switchTab('overview');\n"
        "const linkBtns2 = fakeDoc.getElementById('dashboardBody').querySelectorAll('.dash-card-link');\n"
        "if (linkBtns2[1]) { linkBtns2[1].onclick(); navSeq.push(dash.tab); }\n"
        "const tracesCount = fakeDoc.getElementById('dashboardBody').querySelectorAll('.dash-task-row').length;\n"
        "dash.close();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  taskCount: taskRows.length, watchCount: watchRows.length,\n"
        "  pausedSub, pausedTitleAttr: pausedTitle.title || '',\n"
        "  firstTitleText: firstTitle.textContent, firstTitleAttr: firstTitle.title || '',\n"
        "  rowType: taskRows[0].type,\n"
        "  failedCls: failedSub.className, runningCls: runningSub.className, ndCls: ndSub.className,\n"
        "  runningSub: runningSub.textContent,\n"
        "  linkTags: linkBtns.map((b) => b.tagName), linkTypes: linkBtns.map((b) => b.type),\n"
        "  hintTags: hints.map((h) => h.tagName), navSeq, tracesCount,\n"
        "}));"
    )
    assert out["watchCount"] == 2
    assert out["taskCount"] == 4
    assert "已暂停" in out["pausedSub"]
    assert "下次" not in out["pausedSub"] and "到点" not in out["pausedSub"]
    assert out["pausedTitleAttr"].startswith("长盯盘_a1b2c3d4e5f6")
    title_txt = out["firstTitleText"]
    assert "\n" not in title_txt and "`" not in title_txt
    assert "b094d2d0f8d1b3cc8566f27e0b01abd19fe6dbcc" in out["firstTitleText"]
    assert out["firstTitleAttr"] == out["firstTitleText"]
    assert out["rowType"] == "button"
    assert "st-failed" in out["failedCls"]
    assert "st-running" in out["runningCls"]
    assert "st-need_decision" in out["ndCls"]
    assert re.search(
        r"coder · 运行中 · \d{1,2}/\d{1,2} \d{2}:\d{2}",
        out["runningSub"],
    )
    assert out["linkTags"] == ["BUTTON", "BUTTON"]
    assert out["linkTypes"] == ["button", "button"]
    assert "SPAN" in out["hintTags"]
    assert out["navSeq"] == ["watches", "specialists"]
    assert out["tracesCount"] == 6


class _CdpClient:
    def __init__(self, ws: Any) -> None:
        self.ws = ws
        self.seq = 0
        self.exceptions: list[str] = []
        self.console_errors: list[str] = []

    async def cmd(self, method: str, params: dict[str, Any] | None = None) -> Any:
        self.seq += 1
        mid = self.seq
        await self.ws.send(
            json.dumps({"id": mid, "method": method, "params": params or {}})
        )
        while True:
            raw = json.loads(await asyncio.wait_for(self.ws.recv(), timeout=15))
            if raw.get("method") == "Runtime.exceptionThrown":
                detail = raw["params"]["exceptionDetails"]
                self.exceptions.append(
                    str(detail.get("exception", {}).get("description", detail.get("text")))
                )
            elif raw.get("method") == "Runtime.consoleAPICalled":
                if raw["params"].get("type") == "error":
                    self.console_errors.append(str(raw["params"].get("args")))
            if raw.get("id") == mid:
                if "error" in raw:
                    raise RuntimeError(f"{method}: {raw['error']}")
                return raw.get("result", {})

    async def eval(self, expr: str) -> Any:
        res = await self.cmd(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True, "awaitPromise": True},
        )
        return res.get("result", {}).get("value")

    async def wait_for(self, expr: str, max_wait: float = 8.0) -> None:
        deadline = time.monotonic() + max_wait
        while time.monotonic() < deadline:
            if await self.eval(expr):
                return
            await asyncio.sleep(0.05)
        raise AssertionError(f"Timed out waiting for: {expr}")

    async def shot(self, path: Path) -> None:
        import base64

        res = await self.cmd("Page.captureScreenshot", {"format": "png"})
        png = base64.b64decode(res["data"])
        await asyncio.to_thread(path.write_bytes, png)


async def _seed_visual_stack(
    root: Path, im_store: Any = None
) -> tuple[str, str, Any, Any, NikaLedger]:
    import uvicorn

    db_path = root / "visual.db"
    await asyncio.to_thread(_seed_dashboard_db, db_path)
    ledger = NikaLedger(db_path)
    spec_weights = {"main": 1.8, "coder": 3.2, "top_talent": 1.1, "doc_research": 0.9, "eval": 1.4}
    raw = sqlite3.connect(db_path)
    raw.execute("DELETE FROM usage_stats")
    for d in range(14):
        day = (datetime.now(UTC) - timedelta(days=13 - d)).strftime("%Y-%m-%d")
        wave = 1.0 + 0.45 * ((d * 7) % 5) / 4.0 + (0.3 if d % 6 in (4, 5) else 0.0)
        for spec, weight in spec_weights.items():
            inp = int((9000 + d * 1300) * weight * wave)
            outp = int((2400 + d * 420) * weight * wave)
            cached = int(inp * 0.62)
            if d in (2, 5, 9):
                inp = outp = cached = 0
            raw.execute(
                "INSERT INTO usage_stats(day_utc, specialist, provider_name, model_id, "
                "input_tokens, output_tokens, cached_tokens, est_cost_usd, created_at) "
                "VALUES (?, ?, 'qianxun', 'gemini-4-neon', ?, ?, ?, ?, ?)",
                (day, spec, inp, outp, cached, round((inp + outp) / 1e6 * 1.2, 4), f"{day}T10:00:00Z"),
            )
    long_hash = "b094d2d0f8d1b3cc8566f27e0b01abd19fe6dbcc"
    base_hash = "2aef0783b755876b86e72bc146266894961b5f90"
    now_utc = datetime.now(UTC)
    visual_tasks = [
        (
            "vis_wish",
            "main",
            "running",
            "/wish 这个界面要fixing一下提个PR修一下吧\n\n"
            "[Attachments]\n"
            "- image:att_example0000000000000001 "
            "(path=/workspace/long_unbroken_directory_segment/"
            "screenshot_overflow.png)\n请给出完整修复方案与浏览器实测数据",
        ),
        (
            "vis_btw",
            "eval",
            "failed",
            f"对刚完成的 Issue #26 `/btw` 只读旁路快问 "
            f"commit `{long_hash}`（叠在 `{base_hash}`）做独立对抗复测",
        ),
        (
            "vis_css",
            "coder",
            "done",
            "修复 `/workspace/project/src/nika/web/static/styles.css` 中 "
            f"`{long_hash}` 长串把 `.dash-task-row` "
            "撑破到 39881px 的问题",
        ),
        (
            "vis_arch",
            "top_talent",
            "need_decision",
            "架构评审长串 " + "Ab3dEfGh12345678" * 10 + " 拍板",
        ),
        (
            "vis_done",
            "doc_research",
            "done",
            "验证桌面双主题与移动端下看板卡片无横向滚动条",
        ),
    ]
    for idx, (tid, spec, status, prompt) in enumerate(visual_tasks):
        ts = (now_utc + timedelta(seconds=idx)).isoformat()
        raw.execute(
            "INSERT INTO tasks(task_id, session_id, thread_key, kind, "
            "specialist, depth, status, prompt, created_at, updated_at) "
            "VALUES (?, ?, ?, 'ingress', ?, 0, ?, ?, ?, ?)",
            (tid, f"sess_{tid}", f"web:{tid}", spec, status, prompt, ts, ts),
        )
    raw.commit()
    raw.close()

    watch_specs = [
        ("GitHub Issue 清零巡检", "每 10 小时扫描 open issues，自动复现并提交 Draft PR。", "active", "watch"),
        ("Compaction 主站冒烟盯盘", "观察 FDI25 摘要截断率与 P99 延迟，直到连续 3 轮零截断。", "sleeping", "watch"),
        ("MR !7456 网关兼容性拍板", "等待方案 A（env-ctrl 流式写文件）评审结论。", "need_decision", "watch"),
        ("KAB 40 题瑞士轮基线", "已完成 160 场对局，Elo 反超基线 52 分。", "done", "watch"),
    ]
    for name, goal, st, _ in watch_specs:
        w = await ledger.create_watch(
            owner_thread_key="web:owner",
            name=name,
            goal=goal,
            wake_spec={"interval_sec": 36000},
            autonomy="pr_only",
            state=st,
            next_check_at=(datetime.now(UTC) + timedelta(minutes=25)).isoformat() if st in ("active", "sleeping") else None,
            max_wakes=0,
        )
        await ledger.merge_watch_cursor(w.watch_id, {"last_repo": "12bitsD/nika", "open_issues": 4}, standing_note="只提 Draft PR，合并先问我")
        await ledger.claim_watch_work(w.watch_id, "issue:40", {"status": "in_progress"})
        await ledger.update_watch_state(
            w.watch_id,
            st,
            next_check_at=w.next_check_at,
            tokens_used=48200,
            last_receipt={"wake": 6, "until_satisfied": st == "done", "exit_code": 0, "count": 4},
        )
    stale_wake = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    for idx, (expr, prompt) in enumerate(
        (
            (
                "0 21 * * *",
                f"继续清理 LOOP commit {base_hash} 每晚汇总进展",
            ),
            (
                "2026-12-12T09:30:00Z",
                "明早检查 Chat HBase 加密灰度告警",
            ),
        )
    ):
        kind = "cron" if " " in expr and "T" not in expr else "once"
        sched = await ledger.create_schedule(
            kind=kind,
            expr=expr,
            prompt=prompt,
            next_run_at=(datetime.now(UTC) + timedelta(hours=3)).isoformat(),
        )
        if idx == 0:
            await ledger.update_watch_state(
                f"watch_{sched.schedule_id}",
                "paused",
                next_check_at=stale_wake,
            )

    mem = root / "memory"
    init_git_repo(
        mem,
        {
            "MEMORY.md": (
                "# 全局共享记忆\n\n"
                "- 所有分身（main / coder / eval / top_talent / doc_research）共用这份记忆库。\n"
                "- 偏好：结论先行、说人话、变更先生效前卡人工确认。\n"
                "- 当前主线：Chat HBase KMS 加密、Watch 盯盘内核、Studio 看板。\n\n"
                "## 今日待办\n\n1. 验收 Dashboard 双主题视觉\n2. 交叉评审 Watch PR\n"
            ),
            "topics/hbase_kms.md": "# Chat HBase 加密\n\n国内与海外统一 **AES-256-GCM**，旧 Keyset 保留用于解密历史消息。\n",
            "topics/watch_design.md": "# Watch 盯盘设计\n\n单飞租约 + `dirty` 合并唤醒，`until` 基于外部确定性事实判定。\n",
            "topics/kab_baseline.md": "# KAB 评测基线\n\n跑纯 1v1 formal 40 题，注意附件镜像版本一致性。\n",
            ("topics/" + "long_topic_slug_" * 5 + ".md"): (
                "# 超长无断行 slug " + "a1b2c3d4e5f6" * 6 + "\n"
            ),
        },
    )
    def _git(*args: str) -> None:
        subprocess.run(
            ["git", "-C", str(mem), *args], check=True, capture_output=True
        )

    await asyncio.to_thread(_git, "add", ".")
    for msg in (
        "docs(memory): 记录 HBase 加密与 Watch 设计结论",
        "chore(memory): 更新今日研发重点",
        "fix(memory): 复核提交 2aef0783b755876b86e72bc146266894961b5f90",
    ):
        await asyncio.to_thread(_git, "commit", "--allow-empty", "-m", msg)

    auth = SingleUserAuth.from_plaintext("dash-pass")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=_NoopSched(),  # type: ignore[arg-type]
                allowlist=frozenset({"ou_owner"})
            ),
            auth=auth,
            ledger=ledger,
            memory_dir=mem,
            im_settings_store=im_store,
            im_bridge_status=lambda: {
                'connected': True,
                'mode': 'lark_cli_event',
                'card_actions_ready': True,
            },
        )
    )
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="off")
    server = uvicorn.Server(cfg)
    serve_sock = socket.socket()
    serve_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    serve_sock.bind(("127.0.0.1", port))
    serve_sock.listen(64)
    serve_sock.set_inheritable(True)
    task = asyncio.create_task(server.serve(sockets=[serve_sock]))
    def _wait_ready() -> None:
        deadline = time.monotonic() + 5
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)

    await asyncio.to_thread(_wait_ready)
    return f"http://127.0.0.1:{port}", auth.login("127.0.0.1", "dash-pass").token, task, server, ledger


def _compact_audit_js(body_id: str, *, overview: bool) -> str:
    return (
        "(() => {"
        f"const body = document.getElementById('{body_id}');"
        "const rows = [...body.querySelectorAll('.dash-compact-row, .dash-task-row')];"
        "const outOfCard = rows.filter((r) => {"
        "  const card = r.closest('.dash-card');"
        "  if (!card) return true;"
        "  const rb = r.getBoundingClientRect(), cb = card.getBoundingClientRect();"
        "  return rb.right > cb.right + 1 || rb.left < cb.left - 1 || r.scrollWidth > r.clientWidth + 1;"
        "}).map((r) => ({cls: r.className, w: r.getBoundingClientRect().width}));"
        "const badChevron = [...body.querySelectorAll('.dash-task-row')].filter((r) => {"
        "  const ch = r.querySelector('.dash-task-chevron'), cb = r.closest('.dash-card').getBoundingClientRect();"
        "  if (!ch) return true;"
        "  const b = ch.getBoundingClientRect();"
        "  return b.right > cb.right - 6 || b.left < cb.left;"
        "}).length;"
        "const titles = [...body.querySelectorAll('.dash-compact-title')];"
        "const ellipsized = titles.filter((t) => t.scrollWidth > t.clientWidth + 1);"
        "const badTooltip = titles.filter((t) => !t.title).length;"
        "const dirtyTaskTitle = [...body.querySelectorAll('.dash-task-row .dash-compact-title')]"
        "  .filter((t) => /[\\n`\\t]/.test(t.textContent)).length;"
        "const badEllipsisCss = ellipsized.filter((t) => getComputedStyle(t).textOverflow !== 'ellipsis').length;"
        "const pausedSubs = [...body.querySelectorAll('.dash-compact-row')]"
        "  .filter((r) => r.querySelector('.st-paused'))"
        "  .map((r) => r.querySelector('.dash-compact-sub').textContent);"
        "const linkBtns = [...body.querySelectorAll('.dash-card-link')];"
        "return {"
        "  scrollWidth: body.scrollWidth, clientWidth: body.clientWidth,"
        "  bodyOverflow: body.scrollWidth > body.clientWidth + 1,"
        "  watchRows: body.querySelectorAll('.dash-compact-row').length,"
        "  taskRows: body.querySelectorAll('.dash-task-row').length,"
        "  outOfCard, badChevron, ellipsizedCount: ellipsized.length, badEllipsisCss,"
        "  badTooltip, dirtyTaskTitle, pausedSubs,"
        f"  linkTags: {'linkBtns.map((b) => b.tagName)' if overview else '[]'},"
        "};"
        "})()"
    )


@pytest.mark.skipif(chromium_bin() is None, reason="chromium missing")
async def test_dashboard_real_chromium_visual_and_layout_pass(
    tmp_path: Path,
) -> None:
    import websockets

    base, token, serve_task, server, ledger = await _seed_visual_stack(tmp_path / "vis")
    profile = tmp_path / "chrome-profile"
    chrome, browser_ws = await asyncio.to_thread(spawn_chromium, profile)
    dbg_http = "http://" + browser_ws.split("://", 1)[1].split("/", 1)[0]
    shots: list[str] = []
    metrics: dict[str, Any] = {}
    try:
        ws_url = ""
        async with httpx.AsyncClient(trust_env=False) as hc:
            targets = (await hc.get(f"{dbg_http}/json/list")).json()
            page = next((t for t in targets if t.get("type") == "page"), None)
            if page:
                ws_url = page["webSocketDebuggerUrl"]
        assert ws_url, f"Chromium page target missing from {dbg_http}/json/list"

        async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = _CdpClient(ws)
            await cdp.cmd("Page.enable")
            await cdp.cmd("Runtime.enable")
            await cdp.cmd("Network.enable")
            host_port = base.split("://", 1)[1]
            host, port_s = host_port.split(":")
            await cdp.cmd(
                "Network.setCookie",
                {"name": "nika_session", "value": token, "domain": host, "path": "/"},
            )

            async def open_tab(theme: str, tab: str) -> None:
                await cdp.eval(
                    f"localStorage.setItem('nika-theme', '{theme}');"
                    f"document.documentElement.dataset.theme = '{theme}';"
                )
                await cdp.eval(
                    "(() => { const btns = [...document.querySelectorAll('#dashTabs .dash-tab, #mdashTabs .dash-tab')];"
                    "const labels = {overview:'总览', watches:'自动化', "
                    "specialists:'分身与用量', memory:'记忆'};"
                    "const b = btns.find((x) => x.textContent.trim() === labels['" + tab + "']); b?.click(); return true; })()"
                )
                await asyncio.sleep(0.15)

            # Desktop 1440x900, both themes x 4 tabs
            await cdp.cmd(
                "Emulation.setDeviceMetricsOverride",
                {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False},
            )
            await cdp.cmd("Page.navigate", {"url": base + "/"})
            await cdp.wait_for("!document.getElementById('appView').classList.contains('hidden')")
            await cdp.eval("document.getElementById('dashboardBtn').click()")
            await cdp.wait_for("document.querySelectorAll('#dashboardBody .dash-trend-svg *').length > 0")

            for theme in ("amber", "paper"):
                for tab in ("overview", "watches", "specialists", "memory"):
                    await open_tab(theme, tab)
                    out_png = Path(f"/tmp/nika_dash_{theme}_{tab}.png")
                    await cdp.shot(out_png)
                    shots.append(str(out_png))
                    clipped = await cdp.eval(
                        "(() => [...document.querySelectorAll('#dashboardBody *')].filter((e) => {"
                        "const cs = getComputedStyle(e);"
                        "if (cs.overflowX !== 'visible' || e.closest('pre') || e.tagName === 'svg' || e.closest('svg')) return false;"
                        "return e.scrollWidth > e.clientWidth + 2 && e.clientWidth > 0;"
                        "}).map((e) => e.className).slice(0, 6))()"
                    )
                    assert clipped == [], (theme, tab, clipped)
                    audit = await cdp.eval(
                        _compact_audit_js("dashboardBody", overview=tab == "overview")
                    )
                    assert not audit["bodyOverflow"], (theme, tab, audit)
                    assert audit["outOfCard"] == [], (theme, tab, audit)
                    assert audit["badChevron"] == 0, (theme, tab, audit)
                    if tab in ("overview", "specialists"):
                        assert audit["badEllipsisCss"] == 0, (theme, tab, audit)
                        assert audit["badTooltip"] == 0, (theme, tab, audit)
                        assert audit["dirtyTaskTitle"] == 0, (theme, tab, audit)
                    if tab == "overview":
                        assert audit["ellipsizedCount"] >= 1, (theme, tab, audit)
                        assert audit["watchRows"] == 4, audit
                        assert audit["taskRows"] == 4, audit
                        assert audit["linkTags"] == ["BUTTON", "BUTTON"], audit
                        assert len(audit["pausedSubs"]) == 1, audit
                        assert "已暂停" in audit["pausedSubs"][0], audit
                        assert "下次" not in audit["pausedSubs"][0], audit
                        assert "到点" not in audit["pausedSubs"][0], audit
                        # Header card links switch to the matching tab.
                        await cdp.eval(
                            "document.querySelector('#dashboardBody .dash-card-link').click()"
                        )
                        assert await cdp.eval(
                            "Boolean(document.querySelector('#dashboardBody .dash-watch-grid'))"
                        )
                        await open_tab(theme, "overview")
                        await cdp.eval(
                            "document.querySelectorAll('#dashboardBody .dash-card-link')[1].click()"
                        )
                        assert await cdp.eval(
                            "Boolean(document.querySelector('#dashboardBody .dash-spec-grid'))"
                        )
                        await open_tab(theme, "overview")
                        if theme == "paper":
                            # Keyboard Enter activates focused card header button.
                            focused = await cdp.eval(
                                "(() => {"
                                "const b = document.querySelector('#dashboardBody .dash-card-link');"
                                "b.focus();"
                                "return document.activeElement === b && b.tabIndex === 0;"
                                "})()"
                            )
                            assert focused
                            for key_type in ("keyDown", "char", "keyUp"):
                                ev = {
                                    "type": key_type,
                                    "key": "Enter",
                                    "code": "Enter",
                                    "windowsVirtualKeyCode": 13,
                                }
                                if key_type in ("keyDown", "char"):
                                    ev["text"] = "\r"
                                await cdp.cmd("Input.dispatchKeyEvent", ev)
                            assert await cdp.eval(
                                "Boolean(document.querySelector('#dashboardBody .dash-watch-grid'))"
                            )
                            await open_tab(theme, "overview")
                    if tab == "overview":
                        m = await cdp.eval(
                            "(() => {"
                            "const de = document.documentElement;"
                            "const sheet = document.getElementById('dashboardSheet');"
                            "const svg = document.querySelector('.dash-trend-svg').getBoundingClientRect();"
                            "const donut = document.querySelector('.dash-donut-svg').getBoundingClientRect();"
                            "const kpis = [...document.querySelectorAll('#dashboardBody .dash-kpi')].map((e) => e.getBoundingClientRect());"
                            "let overlap = false;"
                            "for (let i=0;i<kpis.length;i++) for (let j=i+1;j<kpis.length;j++) {"
                            "  const a=kpis[i], b=kpis[j];"
                            "  if (a.left < b.right - 1 && a.right > b.left + 1 && a.top < b.bottom - 1 && a.bottom > b.top + 1) overlap = true;"
                            "}"
                            "const ys = [...document.querySelectorAll('.dash-trend-svg path')].flatMap((p) => (p.getAttribute('d') || '').match(/-?\\d+(?:\\.\\d+)?/g) || []).map(Number).filter((_, idx) => idx % 2 === 1);"
                            "return {docOverflow: de.scrollWidth > 1440, sheetOverflow: sheet.scrollWidth > sheet.clientWidth,"
                            "trendH: svg.height, trendW: svg.width, donutH: donut.height, kpiOverlap: overlap, kpiCount: kpis.length,"
                            "minPathY: Math.min(...ys), maxPathY: Math.max(...ys)};"
                            "})()"
                        )
                        metrics[f"{theme}_desktop"] = m
                        assert not m["docOverflow"] and not m["sheetOverflow"], m
                        assert m["trendH"] >= 180 and m["trendW"] > 300, m
                        assert m["donutH"] >= 150, m
                        assert not m["kpiOverlap"] and m["kpiCount"] == 4, m
                        assert m["minPathY"] >= 16 and m["maxPathY"] <= 234, m

            # Compact desktop viewport matching user screenshot (1108x403 @2x)
            await cdp.cmd(
                "Emulation.setDeviceMetricsOverride",
                {"width": 1108, "height": 403, "deviceScaleFactor": 2, "mobile": False},
            )
            await open_tab("paper", "overview")
            compact_png = tmp_path / "paper_compact_1108.png"
            await cdp.shot(compact_png)
            shots.append(str(compact_png))
            compact_audit = await cdp.eval(
                _compact_audit_js("dashboardBody", overview=True)
            )
            metrics["paper_compact_1108"] = compact_audit
            assert not compact_audit["bodyOverflow"], compact_audit
            assert compact_audit["outOfCard"] == [], compact_audit
            assert compact_audit["badChevron"] == 0, compact_audit
            assert compact_audit["ellipsizedCount"] >= 1, compact_audit
            assert compact_audit["watchRows"] == 4, compact_audit
            assert compact_audit["taskRows"] == 4, compact_audit

            # Mobile 390x844
            await cdp.eval("document.getElementById('dashboardCloseBtn').click()")
            await cdp.cmd(
                "Emulation.setDeviceMetricsOverride",
                {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True},
            )
            await cdp.eval(
                "localStorage.setItem('nika-theme', 'amber');"
                "document.documentElement.dataset.theme = 'amber';"
                "document.getElementById('appView').dataset.mobilePage = 'chat';"
            )
            await cdp.eval("document.getElementById('mobileNavBtn').click()")
            await cdp.eval("document.getElementById('mOpenDashboard').click()")
            await cdp.wait_for("document.querySelectorAll('#mDashboardBody .dash-trend-svg *').length > 0")
            mob_png = Path("/tmp/nika_dash_mobile_overview.png")
            await cdp.shot(mob_png)
            shots.append(str(mob_png))
            mob_m = await cdp.eval(
                "(() => { const de = document.documentElement;"
                "const page = document.getElementById('mobileDashboard');"
                "const body = document.getElementById('mDashboardBody');"
                "return { docOverflow: de.scrollWidth > 390, pageOverflow: page.scrollWidth > page.clientWidth,"
                "bodyOverflow: body.scrollWidth > body.clientWidth + 1 }; })()"
            )
            metrics["mobile"] = mob_m
            assert not mob_m["docOverflow"] and not mob_m["pageOverflow"], mob_m
            assert not mob_m["bodyOverflow"], mob_m
            mob_audit = await cdp.eval(
                _compact_audit_js("mDashboardBody", overview=True)
            )
            assert mob_audit["outOfCard"] == [], mob_audit
            assert mob_audit["badChevron"] == 0, mob_audit
            assert mob_audit["ellipsizedCount"] >= 1, mob_audit
            assert mob_audit["watchRows"] == 4, mob_audit
            assert mob_audit["taskRows"] == 4, mob_audit

            await cdp.eval("document.getElementById('mdashRefreshBtn').click()")
            await open_tab("amber", "watches")
            mob_w = Path("/tmp/nika_dash_mobile_watches.png")
            await cdp.shot(mob_w)
            shots.append(str(mob_w))

            assert cdp.exceptions == [], cdp.exceptions
            assert cdp.console_errors == [], cdp.console_errors
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=5)
        await ledger.close()
        with suppress(ProcessLookupError):
            os.killpg(chrome.pid, signal.SIGKILL)
        await asyncio.to_thread(chrome.wait, 5)
    try:
        for p in shots:
            size = (await asyncio.to_thread(Path(p).stat)).st_size
            assert size > 8000, p
    finally:
        for p in shots:
            await asyncio.to_thread(Path(p).unlink, True)


# ===========================================================================
# PR 3 final review regressions (each proven red on pre-fix code first)
# ===========================================================================


async def test_watch_settle_preserves_main_plus_child_lineage_tokens(
    tmp_path: Path,
) -> None:
    from nika.watch.watches import WatchRunner
    from tests.support import AckModelProvider, make_scheduler_deps

    storage = build_ledger_store(tmp_path / "settle_tokens.db")
    sched = NikaScheduler(
        make_scheduler_deps(storage, AckModelProvider(), NikaToolRuntime())
    )
    runner = WatchRunner(storage.ledger, sched)
    try:
        w = await storage.ledger.create_watch(
            owner_thread_key="web:o",
            name="Lineage spend",
            goal="g",
            wake_spec={"interval_sec": 600},
        )
        task = await storage.ledger.try_wake_watch(w.watch_id, "timer", "go")
        assert task is not None
        await sched.launch_watch_task(task)
        await asyncio.wait_for(
            sched._runs.wait_settled(task.task_id), timeout=5
        )
        for spec, inp, outp in (("main", 25000, 10000), ("coder", 18000, 7000)):
            await storage.ledger.record_usage(
                UsageEvent(
                    spec, "p", "m", inp, outp, 0, 0.1,
                    thread_key=task.thread_key,
                    task_id=task.task_id,
                    watch_id=w.watch_id,
                )
            )
        mid = await storage.ledger.get_watch(w.watch_id)
        assert mid is not None and mid.tokens_used == 60000

        await storage.ledger.set_task_status(task.task_id, TaskStatus.DONE)
        await runner.reconcile_watches()
        after = await storage.ledger.get_watch(w.watch_id)
        assert after is not None
        assert after.tokens_used == 60000
        assert after.last_receipt.get("tokens_used") == 60000
    finally:
        await sched.close()
        await storage.close()


async def test_memory_redaction_full_pem_cloud_tokens_and_hardlinks(
    tmp_path: Path,
) -> None:
    mem = tmp_path / "mem_redact"
    mem.mkdir()
    (mem / "topics").mkdir()
    pem_body = "MIIBOgIBAAJBAK" + "x" * 40
    rsa_block = (
        "-----BEGIN " + "RSA PRIVATE KEY-----\n"
        + pem_body
        + "\n-----END " + "RSA PRIVATE KEY-----"
    )
    ssh_block = (
        "-----BEGIN " + "OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n"
    )
    gho = "gho_" + "AbCdEfGh_1234567890abcdef"
    slack = "xoxb-" + "123456789012-abcdef"
    aws = "AKIA" + "IOSFODNN7EXAMPLE"
    google = "AIza" + "SyD4fG_1234567890abcdefghijkl"
    (mem / "MEMORY.md").write_text(
        f"before\n{rsa_block}\nafter\n{ssh_block}\n"
        f"tok={gho}\nslack={slack}\naws={aws}\ng={google}\n"
        'api_' + 'key = "' + '0123456789abcdef' * 2 + '"\n',
        encoding="utf-8",
    )
    secret_outside = tmp_path / "outside_secret.md"
    secret_outside.write_text("TOP SECRET HARDLINK CONTENT", encoding="utf-8")
    os.link(secret_outside, mem / "topics" / "linked.md")

    ledger = NikaLedger(tmp_path / "redact.db")
    auth = SingleUserAuth.from_plaintext("pw")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=_NoopSched(),  # type: ignore[arg-type]
                allowlist=frozenset({"ou_owner"}),
            ),
            auth=auth,
            ledger=ledger,
            memory_dir=mem,
        )
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            login = await client.post("/auth/login", json={"password": "pw"})
            client.cookies.set("nika_session", login.cookies["nika_session"])
            r = await client.get("/api/dashboard?days=7")
            assert r.status_code == 200
            memory = r.json()["memory"]
            gm = memory["global_memory"]
            assert pem_body not in gm and "b3BlbnNzaC1rZXktdjEAAAAA" not in gm
            assert "PRIVATE KEY" not in gm
            for secret in (gho, slack, aws, google, "0123456789abcdef0123456789abcdef"):
                assert secret not in gm, secret
            assert "after" in gm
            slugs = {t["slug"] for t in memory["topics"]}
            assert "linked" not in slugs
    finally:
        await ledger.close()


def test_spline_and_sparkline_clamp_control_points_above_axis() -> None:
    out = _run_node(
        f"import {{ renderUsageTrendChart, renderSparkline }} from '{_STATIC}dashboard_charts.js';\n"
        "const vals = [1000, 0, 0, 1000, 0];\n"
        "const days = vals.map((v, i) => ({ day: `2026-12-0${i + 1}`, input_tokens: v, output_tokens: 0, cached_tokens: 0, est_cost_usd: 0 }));\n"
        "const trend = renderUsageTrendChart(days);\n"
        "const spark = renderSparkline(vals);\n"
        "const pathYs = (svg) => [...svg.matchAll(/<path[^>]*\\sd=\"([^\"]+)\"/g)]\n"
        "  .flatMap((m) => [...m[1].matchAll(/[MLC]\\s*([^A-Za-z]+)/g)])\n"
        "  .flatMap((m) => m[1].trim().split(/[\\s,]+/).map(Number))\n"
        "  .filter((_, idx) => idx % 2 === 1);\n"
        "const ty = pathYs(trend);\n"
        "const sy = pathYs(spark);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  minTrendY: Math.min(...ty), maxTrendY: Math.max(...ty),\n"
        "  minSparkY: Math.min(...sy), maxSparkY: Math.max(...sy),\n"
        "}));"
    )
    assert out["minTrendY"] >= 16 and out["maxTrendY"] <= 234, out
    assert out["minSparkY"] >= 4 and out["maxSparkY"] <= 24, out


def test_dashboard_skips_hidden_poll_and_aborts_inflight_on_close() -> None:
    out = _run_node(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "let intervalFn = null;\n"
        "const realSetInterval = globalThis.setInterval;\n"
        "const realClearInterval = globalThis.clearInterval;\n"
        "globalThis.setInterval = (fn) => { intervalFn = fn; return 77; };\n"
        "globalThis.clearInterval = () => {};\n"
        "let calls = 0;\n"
        "let sawSignal = false;\n"
        "let aborted = false;\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  api: (url, opt) => {\n"
        "    calls++;\n"
        "    sawSignal = Boolean(opt && opt.signal);\n"
        "    return new Promise((resolve, reject) => {\n"
        "      const bail = setTimeout(() => resolve({ ok: true, status: 200, json: async () => ({}) }), 300);\n"
        "      if (opt && opt.signal) {\n"
        "        opt.signal.addEventListener('abort', () => {\n"
        "          clearTimeout(bail);\n"
        "          aborted = true;\n"
        "          const err = new Error('aborted');\n"
        "          err.name = 'AbortError';\n"
        "          reject(err);\n"
        "        });\n"
        "      }\n"
        "    });\n"
        "  },\n"
        "});\n"
        "try {\n"
        "  dash.open();\n"
        "  const callsAfterOpen = calls;\n"
        "  dash.close();\n"
        "  await new Promise((r) => realSetInterval(r, 10));\n"
        "  dash.open();\n"
        "  fakeDoc.visibilityState = 'hidden';\n"
        "  const beforeHidden = calls;\n"
        "  intervalFn();\n"
        "  await new Promise((r) => realSetInterval(r, 10));\n"
        "  const hiddenCalls = calls - beforeHidden;\n"
        "  dash.close();\n"
        "  globalThis.setInterval = realSetInterval;\n"
        "  globalThis.clearInterval = realClearInterval;\n"
        "  process.stdout.write(JSON.stringify({ callsAfterOpen, sawSignal, aborted, hiddenCalls }));\n"
        "  process.exit(0);\n"
        "} catch (err) {\n"
        "  globalThis.setInterval = realSetInterval;\n"
        "  globalThis.clearInterval = realClearInterval;\n"
        "  throw err;\n"
        "}"
    )
    assert out["callsAfterOpen"] >= 1
    assert out["sawSignal"] is True
    assert out["aborted"] is True
    assert out["hiddenCalls"] == 0


def test_dashboard_watch_notify_card_target_switch_and_focus_guard() -> None:
    out = _run_node(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "const calls = [];\n"
        "const dashData = {\n"
        "  overview: { pending_decisions: 0, watches: { total: 2 },\n"
        "    tasks: {}, recent_tasks: [], tokens_total: 0 },\n"
        "  watches: { active: [], attention: [] },\n"
        "  specialists: [], usage_daily: [], memory: { global: '' },\n"
        "};\n"
        "const watches = [\n"
        "  { watch_id: 'w1', name: 'Issue sweep', kind: 'watch', state: 'active',\n"
        "    target_source: 'web', wake_count: 1, tokens_used: 100 },\n"
        "  { watch_id: 'w2', name: 'Daily recap', kind: 'schedule', state: 'sleeping',\n"
        "    target_source: 'feishu_dm', wake_count: 3, tokens_used: 200 },\n"
        "];\n"
        "const imPayload = {\n"
        "  ok: true,\n"
        "  settings: { enabled: true, ws_transport: 'lark_cli_event',\n"
        "    owner_open_id: 'ou_owner', allowlist: [], burst_window_ms: 1200,\n"
        "    home_channel_id: 'oc_home' },\n"
        "  bridge: { connected: true, mode: 'lark_cli_event', action_card_ready: true },\n"
        "  checks: [],\n"
        "};\n"
        "const api = async (url, opt = {}) => {\n"
        "  calls.push({ url, method: opt.method || 'GET', body: opt.body || '' });\n"
        "  if (url.startsWith('/api/im/status')) return { ok: true, json: async () => imPayload };\n"
        "  if (url.startsWith('/api/dashboard')) return { ok: true, json: async () => dashData };\n"
        "  if (url === '/api/watches') return { ok: true, json: async () => ({ watches }) };\n"
        "  if (opt.method === 'PATCH') {\n"
        "    const b = JSON.parse(opt.body);\n"
        "    return { ok: true, json: async () => ({ ok: true, watch: { ...watches[0], ...b } }) };\n"
        "  }\n"
        "  return { ok: true, json: async () => ({ ok: true }) };\n"
        "};\n"
        "const dash = new DashboardController(fakeDoc, { api });\n"
        "dash.opened = true;\n"
        "dash.tab = 'watches';\n"
        "await dash.refresh();\n"
        "const body = fakeDoc.getElementById('dashboardBody');\n"
        "const notifyCard = body.querySelector('.dash-notify-card');\n"
        "const summaryText = notifyCard.querySelector('.dash-notify-summary').textContent;\n"
        "const countsText = notifyCard.querySelector('.dash-kind-tag').textContent;\n"
        "dash.notifyToggleBtn.onclick();\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const ownerInput = dash.imSettings.els.owner;\n"
        "ownerInput.value = 'ou_editing_unsaved';\n"
        "ownerInput.dispatchEvent?.('input', { target: ownerInput });\n"
        "dash.imSettings.dirty = true;\n"
        "ownerInput.focus();\n"
        "await dash.refresh(true);\n"
        "const quietKeptFocus = fakeDoc.activeElement === ownerInput;\n"
        "const quietKeptDraft = ownerInput.value === 'ou_editing_unsaved';\n"
        "const quietKeptExpanded = dash.imExpanded === true;\n"
        "// Manual re-render detaches and reattaches the live card, restoring focus\n"
        "dash.renderBody();\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const manualKeptFocus = fakeDoc.activeElement === ownerInput;\n"
        "const manualKeptDraft = ownerInput.value === 'ou_editing_unsaved';\n"
        "const sel = body.querySelector('.dash-watch-target');\n"
        "sel.value = 'feishu_dm';\n"
        "await sel.onchange();\n"
        "const countsAfter = dash.notifyCountsEl.textContent;\n"
        "// Android-style tap (no focus, clean form): poll still keeps panel expanded\n"
        "fakeDoc.activeElement = null;\n"
        "dash.imSettings.dirty = false;\n"
        "await dash.refresh(true);\n"
        "const unfocusedKeptExpanded = dash.imExpanded && !dash.notifyBodyEl.classList.contains('hidden');\n"
        "// Focus on a watch action button must NOT freeze watch-list polling\n"
        "const runBtn = body.querySelector('.dash-watch-actions').querySelector('button');\n"
        "runBtn.focus();\n"
        "watches[0].wake_count = 99;\n"
        "await dash.refresh(true);\n"
        "const watchListUpdated = body.textContent.includes('99 次');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  unfocusedKeptExpanded, watchListUpdated,\n"
        "  hasCard: Boolean(notifyCard), summaryText, countsText,\n"
        "  quietKeptFocus, quietKeptDraft, quietKeptExpanded,\n"
        "  manualKeptFocus, manualKeptDraft, countsAfter, calls,\n"
        "}));"
    )
    assert out["hasCard"] is True
    assert "oc_home" in out["summaryText"]
    assert out["countsText"] == "飞书 1 · Web 1"
    assert out["quietKeptFocus"] is True
    assert out["quietKeptDraft"] is True
    assert out["quietKeptExpanded"] is True
    assert out["manualKeptFocus"] is True
    assert out["manualKeptDraft"] is True
    assert out["countsAfter"] == "飞书 2 · Web 0"
    assert out["unfocusedKeptExpanded"] is True
    assert out["watchListUpdated"] is True
    patch = next(c for c in out["calls"] if c["method"] == "PATCH")
    assert patch["url"] == "/api/watches/w1"
    assert json.loads(patch["body"]) == {"target_source": "feishu_dm"}


@pytest.mark.skipif(chromium_bin() is None, reason="chromium missing")
async def test_dashboard_watch_notify_real_chromium_focus_and_mobile(
    tmp_path: Path,
) -> None:
    import websockets

    from nika.im_settings import ImSettings, ImSettingsStore

    im_store = ImSettingsStore(tmp_path / "im_settings.toml")
    im_store.save(
        ImSettings(
            enabled=True,
            home_channel_id="oc_home_chromium",
            owner_open_id="ou_initial",
        )
    )
    base, token, serve_task, server, ledger = await _seed_visual_stack(
        tmp_path / "vis_notify", im_store=im_store
    )
    chromium = None
    try:
        chromium, browser_ws = await asyncio.to_thread(
            spawn_chromium, tmp_path / "chrome_notify", window_size="1440,900"
        )
        dbg_http = "http://" + browser_ws.split("://", 1)[1].split("/", 1)[0]
        async with httpx.AsyncClient(trust_env=False) as c:
            tabs = (await c.get(f"{dbg_http}/json/list")).json()
        pages = [t for t in tabs if t.get("type") == "page"]
        ws_url = pages[0]["webSocketDebuggerUrl"] if pages else ""
        assert ws_url, f"Chromium page target missing from {dbg_http}/json/list"
        async with websockets.connect(ws_url, max_size=20 * 1024 * 1024) as ws:
            cdp = _CdpClient(ws)
            await cdp.cmd("Page.enable")
            await cdp.cmd("Runtime.enable")
            await cdp.cmd("Network.enable")
            host, _ = base.split("://", 1)[1].split(":")
            await cdp.cmd(
                "Network.setCookie",
                {
                    "name": "nika_session",
                    "value": token,
                    "domain": host,
                    "path": "/",
                },
            )
            await cdp.cmd(
                "Page.addScriptToEvaluateOnNewDocument",
                {
                    "source": (
                        "window.__dashReqs = 0; window.__httpLog = [];"
                        "const origFetch = window.fetch;"
                        "window.fetch = function(...a) {"
                        "  if (String(a[0]).startsWith('/api/dashboard')) window.__dashReqs++;"
                        "  return origFetch.apply(this, a).then((r) => { window.__httpLog.push({u: String(a[0]), m: a[1]?.method || 'GET', s: r.status}); return r; });"
                        "};"
                        "const origInterval = window.setInterval;"
                        "window.setInterval = function(fn, ms, ...rest) {"
                        "  if (ms === 30000) window.__dashPoll = fn;"
                        "  return origInterval.call(this, fn, ms, ...rest);"
                        "};"
                    )
                },
            )
            await cdp.cmd(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": 1280,
                    "height": 900,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                },
            )
            await cdp.cmd("Page.navigate", {"url": base + "/"})
            await cdp.wait_for(
                "!document.getElementById('appView').classList.contains('hidden')"
            )
            await cdp.eval("document.getElementById('dashboardBtn').click()")
            await cdp.wait_for(
                "Boolean(document.querySelector('#dashboardBody .dash-trend-svg'))"
            )
            await cdp.eval(
                "(() => { const b = [...document.querySelectorAll('#dashTabs .dash-tab')]"
                ".find((x) => x.textContent.trim() === '自动化'); b.click(); })()"
            )
            await cdp.wait_for(
                "Boolean(document.querySelector('#dashboardBody .dash-notify-card'))"
            )
            res = await cdp.eval(
                """(async () => {
                  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
                  const toggle = document.querySelector('#dashboardBody .dash-notify-head button');
                  toggle.click();
                  let input = null;
                  for (let i = 0; i < 60; i++) {
                    input = document.querySelector('#dashboardBody [data-im-field="owner"]');
                    if (input) break;
                    await sleep(50);
                  }
                  input.focus();
                  input.value = 'ou_chromium_draft';
                  input.dispatchEvent(new Event('input', { bubbles: true }));
                  input.setSelectionRange(4, 4);
                  window.__dashPoll();
                  await sleep(350);
                  const cur = document.querySelector('#dashboardBody [data-im-field="owner"]');
                  const quiet = {
                    focused: document.activeElement === cur,
                    value: cur.value,
                    sel: cur.selectionStart,
                    expanded: toggle.getAttribute('aria-expanded') === 'true',
                    bodyVisible: !document.querySelector('#dashboardBody .dash-notify-body').classList.contains('hidden'),
                  };
                  const dupIds = () => {
                    const seen = new Set();
                    const dups = [];
                    for (const el of document.querySelectorAll('[id]')) {
                      if (seen.has(el.id)) dups.push(el.id);
                      seen.add(el.id);
                    }
                    return dups;
                  };
                  const allSels = [...document.querySelectorAll('#dashboardBody .dash-watch-target')];
                  window.__allSelVals = allSels.map((el) => el.value);
                  const select = allSels.find((el) => el.value === 'web');
                  const prevVal = select.value;
                  select.value = 'feishu_dm';
                  select.dispatchEvent(new Event('change', { bubbles: true }));
                  await sleep(300);
                  window.__dbgSelect = { prevVal, afterVal: select.value, hasOnchange: typeof select.onchange };
                  const counts = document.querySelector('#dashboardBody .dash-notify-controls .dash-kind-tag').textContent;
                  const fresh = await (await fetch('/api/watches')).json();
                  window.__freshTargets = fresh.watches.map((w) => [w.name, w.target_source]);
                  window.__cardCount = document.querySelectorAll('.dash-notify-controls .dash-kind-tag').length;
                  return {
                    quiet, dups: dupIds(), counts, 
                    noTopImBtn: !document.getElementById('imBtn'),
                    noSettingsImTab: !document.getElementById('settingsTabIm'),
                    summary: document.querySelector('#dashboardBody .dash-notify-summary').textContent,
                  };
                })()"""
            )
            assert res["quiet"] == {
                "focused": True,
                "value": "ou_chromium_draft",
                "sel": 4,
                "expanded": True,
                "bodyVisible": True,
            }, res
            assert res["dups"] == [], res
            assert res["noTopImBtn"] and res["noSettingsImTab"], res
            assert "oc_home_chromium" in res["summary"], res
            assert "飞书 3 · Web 3" in res["counts"], res

            manual = await cdp.eval(
                """(async () => {
                  const input = document.querySelector('#dashboardBody [data-im-field="owner"]');
                  input.focus();
                  input.setSelectionRange(6, 6);
                  document.getElementById('dashRefreshBtn').click();
                  await new Promise((r) => setTimeout(r, 300));
                  const cur = document.querySelector('#dashboardBody [data-im-field="owner"]');
                  return {
                    focused: document.activeElement === cur,
                    value: cur.value,
                    sel: cur.selectionStart,
                  };
                })()"""
            )
            assert manual == {
                "focused": True,
                "value": "ou_chromium_draft",
                "sel": 6,
            }, manual

            await cdp.cmd(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": 390,
                    "height": 844,
                    "deviceScaleFactor": 2,
                    "mobile": True,
                },
            )
            mob = await cdp.eval(
                """(async () => {
                  window.dispatchEvent(new Event('resize'));
                  document.getElementById('mdashRefreshBtn')?.click();
                  await new Promise((r) => setTimeout(r, 300));
                  const seen = new Set();
                  const dups = [];
                  for (const el of document.querySelectorAll('[id]')) {
                    if (seen.has(el.id)) dups.push(el.id);
                    seen.add(el.id);
                  }
                  const mBody = document.getElementById('mDashboardBody');
                  const panel = mBody.querySelector('[data-im-panel]');
                  const owner = mBody.querySelector('[data-im-field="owner"]');
                  return {
                    dups,
                    mobileHasPanel: Boolean(panel),
                    mobileOwnerValue: owner?.value || '',
                    mobileSummary: mBody.querySelector('.dash-notify-summary')?.textContent || '',
                    overflowX: document.documentElement.scrollWidth > window.innerWidth,
                  };
                })()"""
            )
            assert mob["dups"] == [], mob
            assert mob["mobileHasPanel"] is True, mob
            assert mob["mobileOwnerValue"] == "ou_chromium_draft", mob
            assert "oc_home_chromium" in mob["mobileSummary"], mob
            assert mob["overflowX"] is False, mob
            assert not cdp.exceptions, cdp.exceptions
            watches = await ledger.list_watches()
            assert sum(
                1 for w in watches if w.target_source == "feishu_dm"
            ) >= 3
    finally:
        if chromium is not None:
            with suppress(ProcessLookupError):
                os.killpg(chromium.pid, signal.SIGKILL)
            chromium.wait(timeout=5)
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=5)


def test_dashboard_inflight_target_patch_stays_locked_across_rerender() -> None:
    out = _run_node(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "let patchCalls = 0;\n"
        "let releasePatch;\n"
        "const api = (url, opt = {}) => {\n"
        "  if (opt.method === 'PATCH') {\n"
        "    patchCalls += 1;\n"
        "    return new Promise((res) => {\n"
        "      releasePatch = () => res({\n"
        "        ok: true,\n"
        "        json: async () => ({ ok: true, watch: { target_source: 'feishu_dm' } }),\n"
        "      });\n"
        "    });\n"
        "  }\n"
        "  return Promise.resolve({ ok: true, json: async () => ({}) });\n"
        "};\n"
        "const dash = new DashboardController(fakeDoc, { api });\n"
        "dash.opened = true;\n"
        "dash.tab = 'watches';\n"
        "dash.imStatus = { enabled: true, connected: true, home: 'oc_home' };\n"
        "dash.watches = [{\n"
        "  watch_id: 'w_lock', name: '盯盘A', kind: 'watch', state: 'active',\n"
        "  target_source: 'web', wake_spec: {}, match_expr: '', until_expr: '',\n"
        "  cursor: {}, work_keys: {}, standing_notes: [],\n"
        "}];\n"
        "dash.data = { overview: {}, tasks: [], usage: {}, watches: [] };\n"
        "dash.renderBody();\n"
        "const findSel = () => dash.watchListEl.querySelectorAll('.dash-watch-target')[0];\n"
        "const sel1 = findSel();\n"
        "sel1.value = 'feishu_dm';\n"
        "const p = dash.changeWatchTarget(\n"
        "  dash.watches[0], sel1, fakeDoc.createElement('div'),\n"
        ");\n"
        "const disabledBefore = sel1.disabled;\n"
        "// 30s poll re-render while PATCH is still in flight.\n"
        "dash.renderBody();\n"
        "const sel2 = findSel();\n"
        "const rebuilt = sel2 !== sel1;\n"
        "const disabledDuringPoll = sel2.disabled;\n"
        "sel2.value = 'web';\n"
        "void dash.changeWatchTarget(dash.watches[0], sel2, fakeDoc.createElement('div'));\n"
        "const callsWhilePending = patchCalls;\n"
        "releasePatch();\n"
        "await p;\n"
        "const disabledAfter = sel2.disabled;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  disabledBefore: Boolean(disabledBefore), rebuilt,\n"
        "  disabledDuringPoll: Boolean(disabledDuringPoll), callsWhilePending,\n"
        "  disabledAfter: Boolean(disabledAfter),\n"
        "}));"
    )
    assert out["disabledBefore"] is True
    assert out["rebuilt"] is True
    assert out["disabledDuringPoll"] is True
    assert out["callsWhilePending"] == 1
    assert out["disabledAfter"] is False


def test_dashboard_poll_preserves_tabs_details_scroll_and_focus() -> None:
    out = _run_node(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "const dashData = {\n"
        "  overview: { active_watches: 2, pending_decisions: 0 },\n"
        "  usage_daily: [], specialists: [], memory: {},\n"
        "};\n"
        "const watches = [\n"
        "  { watch_id: 'w1', name: 'Alpha', kind: 'watch', state: 'active',\n"
        "    wake_count: 2, tokens_used: 100, cursor: {}, work_keys: {}, standing_notes: [] },\n"
        "  { watch_id: 'w2', name: 'Beta', kind: 'watch', state: 'sleeping',\n"
        "    wake_count: 3, tokens_used: 200, cursor: {}, work_keys: {}, standing_notes: [] },\n"
        "];\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  api: async (url) => {\n"
        "    if (url === '/api/watches') {\n"
        "      return { ok: true, status: 200, json: async () => ({ watches }) };\n"
        "    }\n"
        "    return { ok: true, status: 200, json: async () => dashData };\n"
        "  },\n"
        "});\n"
        "dash.open('watches');\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "const tabsBox = fakeDoc.getElementById('dashTabs');\n"
        "const tabsBefore = [...tabsBox.children];\n"
        "tabsBefore[1].focus();\n"
        "const body = fakeDoc.getElementById('dashboardBody');\n"
        "body.scrollTop = 240;\n"
        "const firstChild = body.children[0];\n"
        "body.querySelectorAll('details')[0].open = true;\n"
        "await dash.refresh(true);\n"
        "const unchanged = {\n"
        "  tabsSame: [...tabsBox.children].every((b, i) => b === tabsBefore[i]),\n"
        "  focusKept: fakeDoc.activeElement === tabsBefore[1],\n"
        "  detailsKept: body.querySelectorAll('details')[0].open === true\n"
        "    && !body.querySelectorAll('details')[1].open,\n"
        "  scrollKept: body.scrollTop === 240,\n"
        "  bodySkipped: body.children[0] === firstChild,\n"
        "};\n"
        "watches[0].wake_count = 99;\n"
        "await dash.refresh(true);\n"
        "const changed = {\n"
        "  tabsSame: [...tabsBox.children].every((b, i) => b === tabsBefore[i]),\n"
        "  focusKept: fakeDoc.activeElement === tabsBefore[1],\n"
        "  detailsKept: body.querySelectorAll('details')[0].open === true\n"
        "    && !body.querySelectorAll('details')[1].open,\n"
        "  scrollKept: body.scrollTop === 240,\n"
        "  updated: body.textContent.includes('99 次'),\n"
        "};\n"
        "const sel = body.querySelectorAll('.dash-watch-target')[1];\n"
        "sel.focus();\n"
        "watches[1].wake_count = 7;\n"
        "await dash.refresh(true);\n"
        "const selectFocusKept = Boolean(\n"
        "  fakeDoc.activeElement?.classList?.contains('dash-watch-target')\n"
        "  && fakeDoc.activeElement?.dataset?.watchId === 'w2',\n"
        ");\n"
        "dash.close();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  unchanged, changed, selectFocusKept,\n"
        "}));"
    )
    assert out["unchanged"] == {
        "tabsSame": True,
        "focusKept": True,
        "detailsKept": True,
        "scrollKept": True,
        "bodySkipped": True,
    }
    assert out["changed"] == {
        "tabsSame": True,
        "focusKept": True,
        "detailsKept": True,
        "scrollKept": True,
        "updated": True,
    }
    assert out["selectFocusKept"] is True


def test_dashboard_watch_control_surfaces_error_and_locks_across_poll() -> None:
    out = _run_node(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "const notices = [];\n"
        "let controlCalls = 0;\n"
        "let dashGets = 0;\n"
        "let failControl = true;\n"
        "const pendingControls = [];\n"
        "const watches = [{\n"
        "  watch_id: 'w1', name: 'Alpha', kind: 'watch', state: 'active',\n"
        "  wake_count: 1, tokens_used: 100,\n"
        "}];\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  notify: (m) => notices.push(m),\n"
        "  api: (url, opt = {}) => {\n"
        "    if (url === '/api/watches/w1/control') {\n"
        "      controlCalls++;\n"
        "      if (failControl) {\n"
        "        return Promise.resolve({\n"
        "          ok: false, status: 409,\n"
        "          json: async () => ({ ok: false, error: '盯盘已在运行中' }),\n"
        "        });\n"
        "      }\n"
        "      return new Promise((res) => {\n"
        "        pendingControls.push(() => res({\n"
        "          ok: true, status: 200, json: async () => ({ ok: true }),\n"
        "        }));\n"
        "      });\n"
        "    }\n"
        "    if (url === '/api/watches') {\n"
        "      return Promise.resolve({\n"
        "        ok: true, status: 200, json: async () => ({ watches }),\n"
        "      });\n"
        "    }\n"
        "    if (url.startsWith('/api/dashboard')) { dashGets++; }\n"
        "    return Promise.resolve({\n"
        "      ok: true, status: 200, json: async () => ({ overview: {} }),\n"
        "    });\n"
        "  },\n"
        "});\n"
        "dash.open('watches');\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "const body = fakeDoc.getElementById('dashboardBody');\n"
        "const runBtn = () => body.querySelectorAll('button')\n"
        "  .find((b) => b.textContent === '立即跑一轮');\n"
        "const getsBeforeFail = dashGets;\n"
        "await runBtn().onclick();\n"
        "const errEl = body.querySelector('.dash-watch-error');\n"
        "const errText = errEl ? errEl.textContent : '';\n"
        "const refreshedOnFail = dashGets > getsBeforeFail;\n"
        "failControl = false;\n"
        "const p1 = runBtn().onclick();\n"
        "watches[0].wake_count = 50;\n"
        "await dash.refresh(true);\n"
        "const btnDuringPoll = runBtn();\n"
        "const disabledDuringPoll = Boolean(btnDuringPoll?.disabled);\n"
        "void btnDuringPoll.onclick();\n"
        "const callsWhilePending = controlCalls;\n"
        "while (pendingControls.length) { pendingControls.shift()(); }\n"
        "await p1;\n"
        "const enabledAfter = !runBtn().disabled;\n"
        "const noDeadBadge = typeof dash.syncPendingBadge === 'undefined';\n"
        "const noMemQuery = !('memQuery' in dash);\n"
        "dash.close();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  notices, errText, refreshedOnFail, controlCalls, callsWhilePending,\n"
        "  disabledDuringPoll, enabledAfter, noDeadBadge, noMemQuery,\n"
        "}));"
    )
    assert any("盯盘已在运行中" in m for m in out["notices"])
    assert "盯盘已在运行中" in out["errText"]
    assert out["refreshedOnFail"] is False
    assert out["callsWhilePending"] == 2
    assert out["disabledDuringPoll"] is True
    assert out["enabledAfter"] is True
    assert out["noDeadBadge"] is True
    assert out["noMemQuery"] is True


def test_dashboard_recovers_from_manual_500_on_next_quiet_poll() -> None:
    out = _run_node(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "let failDash = false;\n"
        "const watches = [{\n"
        "  watch_id: 'w1', name: 'Alpha', kind: 'watch', state: 'active',\n"
        "  wake_count: 1, tokens_used: 100,\n"
        "}];\n"
        "const dashData = { overview: { active_watches: 1 }, usage_daily: [], specialists: [], memory: {} };\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  api: async (url) => {\n"
        "    if (url.startsWith('/api/dashboard') && failDash) {\n"
        "      return { ok: false, status: 500, json: async () => ({}) };\n"
        "    }\n"
        "    if (url === '/api/watches') {\n"
        "      return { ok: true, status: 200, json: async () => ({ watches }) };\n"
        "    }\n"
        "    return { ok: true, status: 200, json: async () => dashData };\n"
        "  },\n"
        "});\n"
        "dash.open('watches');\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "const body = fakeDoc.getElementById('dashboardBody');\n"
        "const initialOk = Boolean(body.querySelector('.dash-watch-card'));\n"
        "failDash = true;\n"
        "await dash.refresh();\n"
        "const errorShown = body.textContent.includes('看板数据加载失败');\n"
        "failDash = false;\n"
        "await dash.refresh(true);\n"
        "const recoveredCard = Boolean(body.querySelector('.dash-watch-card'));\n"
        "const errorCleared = !body.textContent.includes('看板数据加载失败');\n"
        "dash.close();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  initialOk, errorShown, recoveredCard, errorCleared,\n"
        "}));"
    )
    assert out["initialOk"] is True
    assert out["errorShown"] is True
    assert out["recoveredCard"] is True
    assert out["errorCleared"] is True


def test_dashboard_quiet_poll_advances_wake_countdown_without_rebuild() -> None:
    out = _run_node(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "let now = new Date('2026-12-12T02:22:00Z').getTime();\n"
        "Date.now = () => now;\n"
        "const watches = [{\n"
        "  watch_id: 'w1', name: 'Alpha', kind: 'watch', state: 'active',\n"
        "  wake_count: 1, tokens_used: 100,\n"
        "  next_check_at: '2026-12-12T02:23:00Z',\n"
        "}];\n"
        "const dashData = { overview: { active_watches: 1 }, usage_daily: [], specialists: [], memory: {} };\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  api: async (url) => {\n"
        "    if (url === '/api/watches') {\n"
        "      return { ok: true, status: 200, json: async () => ({ watches }) };\n"
        "    }\n"
        "    return { ok: true, status: 200, json: async () => dashData };\n"
        "  },\n"
        "});\n"
        "dash.open('watches');\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "const body = fakeDoc.getElementById('dashboardBody');\n"
        "const tabsBefore = [...fakeDoc.getElementById('dashTabs').children];\n"
        "tabsBefore[1].focus();\n"
        "body.scrollTop = 180;\n"
        "body.querySelectorAll('details')[0].open = true;\n"
        "const metaBefore = body.querySelector('.dash-watch-meta').children[2].textContent;\n"
        "now += 70000;\n"
        "await dash.refresh(true);\n"
        "const metaAfter = body.querySelector('.dash-watch-meta').children[2].textContent;\n"
        "const keptState = body.scrollTop === 180\n"
        "  && body.querySelectorAll('details')[0].open === true\n"
        "  && fakeDoc.activeElement === tabsBefore[1];\n"
        "dash.switchTab('overview');\n"
        "const compactBefore = body.querySelector('.dash-compact-sub').textContent;\n"
        "watches[0].next_check_at = '2026-12-12T02:25:00Z';\n"
        "now = new Date('2026-12-12T02:24:00Z').getTime();\n"
        "await dash.refresh(true);\n"
        "const compactMid = body.querySelector('.dash-compact-sub').textContent;\n"
        "now += 70000;\n"
        "await dash.refresh(true);\n"
        "const compactAfter = body.querySelector('.dash-compact-sub').textContent;\n"
        "dash.close();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  metaBefore, metaAfter, keptState, compactBefore, compactMid, compactAfter,\n"
        "}));"
    )
    assert out["metaBefore"].startswith("1 分钟后")
    assert out["metaAfter"] == "刚刚到点"
    assert out["keptState"] is True
    assert "刚刚到点" in out["compactBefore"]
    assert "1 分钟后" in out["compactMid"]
    assert out["compactAfter"].endswith("刚刚到点")


@pytest.mark.skipif(chromium_bin() is None, reason="chromium missing")
async def test_dashboard_focus_refresh_debounce_clear_real_chromium(
    tmp_path: Path,
) -> None:
    import contextlib

    import websockets

    base, token, serve_task, server, ledger = await _seed_visual_stack(tmp_path / "focus")
    for name in ("Alpha", "Beta"):
        await ledger.create_watch(owner_thread_key="web:o", name=name, goal="g", state="sleeping")
    chrome, browser_ws = await asyncio.to_thread(spawn_chromium, tmp_path / "chrome")
    dbg_http = "http://" + browser_ws.split("://", 1)[1].split("/", 1)[0]
    try:
        ws_url = ""
        async with httpx.AsyncClient(trust_env=False) as hc:
            targets = (await hc.get(f"{dbg_http}/json/list")).json()
            page = next((t for t in targets if t.get("type") == "page"), None)
            if page:
                ws_url = page["webSocketDebuggerUrl"]
        assert ws_url
        host_port = base.split("://", 1)[1]
        host = host_port.split(":")[0]
        async with websockets.connect(ws_url, max_size=16_000_000) as ws:
            cdp = _CdpClient(ws)
            await cdp.cmd("Page.enable")
            await cdp.cmd("Runtime.enable")
            await cdp.cmd(
                "Network.setCookie",
                {"name": "nika_session", "value": token, "domain": host, "path": "/"},
            )
            await cdp.cmd(
                "Emulation.setDeviceMetricsOverride",
                {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False},
            )
            await cdp.cmd("Page.navigate", {"url": base + "/"})
            await cdp.wait_for("!document.getElementById('appView').classList.contains('hidden')")
            await cdp.eval("document.getElementById('dashboardBtn').click()")
            await cdp.wait_for("Boolean(document.querySelector('#dashboardBody .dash-card-link'))")
            # 1. Focus a [data-focus-key] element and click refresh (full reload),
            #    then quiet poll. NodeList has no .find() in real Chromium.
            focus_probe = await cdp.eval(
                "(async () => {"
                "const btn = document.querySelector('#dashboardBody [data-focus-key]');"
                "const key = btn?.dataset?.focusKey || '';"
                "btn?.focus();"
                "document.getElementById('dashRefreshBtn').click();"
                "await new Promise((r) => setTimeout(r, 350));"
                "const status = document.getElementById('dashboardBody').textContent || '';"
                "const focusedAfterRefresh = document.activeElement?.dataset?.focusKey || '';"
                "btn?.focus();"
                "window.dispatchEvent(new Event('focus'));"
                "await new Promise((r) => setTimeout(r, 100));"
                "const focusedAfterPoll = document.activeElement?.dataset?.focusKey || '';"
                "return { key, focusedAfterRefresh, focusedAfterPoll,"
                "  loadFailed: status.includes('看板数据加载失败') };"
                "})()"
            )
            assert focus_probe["key"], focus_probe
            assert focus_probe["loadFailed"] is False, focus_probe
            assert focus_probe["focusedAfterRefresh"] == focus_probe["key"], focus_probe
            assert focus_probe["focusedAfterPoll"] == focus_probe["key"], focus_probe

            # 2. Switch to watches, type into search, click clear within 200ms:
            #    stale debounce must not resurrect the cleared query.
            debounce_probe = await cdp.eval(
                "(async () => {"
                "[...document.querySelectorAll('#dashTabs .dash-tab')].find((b) => b.textContent.trim() === '自动化').click();"
                "await new Promise((r) => setTimeout(r, 100));"
                "const s = document.querySelector('#dashboardBody .dash-filter-search');"
                "s.focus();"
                "s.value = 'Alpha';"
                "s.dispatchEvent(new Event('input', { bubbles: true }));"
                "await new Promise((r) => setTimeout(r, 250));"
                "const qApplied = s.value;"
                "const activeHidden = !document.querySelector('#dashboardBody .dash-watch-grid').textContent.includes('Beta');"
                "s.value = 'Beta';"
                "s.dispatchEvent(new Event('input', { bubbles: true }));"
                "document.querySelector('#dashboardBody .dash-filter-bar .hidden, #dashboardBody .dash-filter-bar button:not(.hidden)') && [...document.querySelectorAll('#dashboardBody .dash-filter-bar button')].find((b) => b.textContent.includes('清空筛选')).click();"
                "await new Promise((r) => setTimeout(r, 300));"
                "const sAfter = document.querySelector('#dashboardBody .dash-filter-search');"
                "const liveClear = [...document.querySelectorAll('#dashboardBody .dash-filter-bar button')].find((b) => b.textContent.includes('清空筛选'));"
                "return { qApplied, activeHidden, clearHidden: liveClear.classList.contains('hidden'),"
                "  domAfterClear: sAfter.value,"
                "  alphaShown: document.querySelector('#dashboardBody .dash-watch-grid').textContent.includes('Alpha') };"
                "})()"
            )
            assert debounce_probe == {
                "qApplied": "Alpha",
                "activeHidden": True,
                "clearHidden": True,
                "domAfterClear": "",
                "alphaShown": True,
            }, debounce_probe
            assert cdp.exceptions == [], cdp.exceptions
    finally:
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=5)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(chrome.pid, signal.SIGKILL)
        await asyncio.to_thread(chrome.wait, 5)
        await ledger.close()
