"""Studio Dashboard (#40): lineage, indexed API proof, Node SVG/XSS, Chromium."""

from __future__ import annotations

import asyncio
import json
import os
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
from support import STATIC_URI as _STATIC
from support import build_ledger_store, init_git_repo, make_scheduler_deps
from support import run_web_module as _run_node

from nika.auth import SingleUserAuth
from nika.contracts import TaskStatus
from nika.db import NikaLedger
from nika.feishu import FeishuAdapter
from nika.http_app import HttpDaemonDeps, create_http_app
from nika.http_dashboard import (
    SQL_RECENT_TASKS,
    SQL_TASK_COUNTS_BY_SPECIALIST,
    SQL_TASK_STATUS_OVERVIEW,
    SQL_USAGE_BY_SPECIALIST,
    SQL_USAGE_DAILY,
    SQL_WATCH_COUNTS,
    redact_secrets,
)
from nika.models import USAGE_LINEAGE, RoutingModelProvider, UsageEvent
from nika.scheduler import NikaScheduler
from nika.tools import NikaToolRuntime

SPECS = ("main", "coder", "top_talent", "doc_research", "eval")


def _seed_dashboard_db(db_path: Path) -> dict[str, int]:
    seed = NikaLedger(db_path)
    seed._executor.shutdown(wait=False)
    seed._conn.close()
    if seed._read_conn is not None:
        seed._read_conn.close()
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
            if ledger._read_conn is not None:
                ledger._read_conn.set_trace_callback(statements.append)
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
            p95 = latencies[int(len(latencies) * 0.95)]
            assert p95 < 25, f"p95={p95:.2f}ms"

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


async def _seed_visual_stack(root: Path) -> tuple[str, str, Any, Any, NikaLedger]:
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
    for expr, prompt in (
        ("0 21 * * *", "每晚 21:30 汇总今日研发进展与明日三件重点"),
        ("2026-12-12T09:30:00Z", "明早检查 Chat HBase 加密灰度告警"),
    ):
        kind = "cron" if " " in expr and "T" not in expr else "once"
        await ledger.create_schedule(
            kind=kind,
            expr=expr,
            prompt=prompt,
            next_run_at=(datetime.now(UTC) + timedelta(hours=3)).isoformat(),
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


def _spawn_chromium(profile: Path, port: int) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [
            "/usr/bin/chromium",
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            f"--user-data-dir={profile}",
            f"--remote-debugging-port={port}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


@pytest.mark.skipif(not Path("/usr/bin/chromium").exists(), reason="chromium missing")
async def test_dashboard_real_chromium_visual_and_layout_pass(
    tmp_path: Path,
) -> None:
    import websockets

    base, token, serve_task, server, ledger = await _seed_visual_stack(tmp_path / "vis")
    chrome_port = 0
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        chrome_port = s.getsockname()[1]
    profile = tmp_path / "chrome-profile"
    chrome = await asyncio.to_thread(
        _spawn_chromium, profile, chrome_port
    )
    shots: list[str] = []
    metrics: dict[str, Any] = {}
    try:
        ws_url = ""
        async with httpx.AsyncClient() as hc:
            for _ in range(100):
                try:
                    targets = (await hc.get(f"http://127.0.0.1:{chrome_port}/json")).json()
                    page = next((t for t in targets if t.get("type") == "page"), None)
                    if page:
                        ws_url = page["webSocketDebuggerUrl"]
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.05)
        assert ws_url, "Chromium DevTools endpoint did not come up"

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
                    "const labels = {overview:'总览', watches:'盯盘', specialists:'分身与用量', memory:'记忆'};"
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
            await cdp.wait_for("Boolean(document.querySelector('#dashboardBody .dash-trend-svg'))")
            await asyncio.sleep(0.25)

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
            await cdp.wait_for("Boolean(document.querySelector('#mDashboardBody .dash-trend-svg'))")
            await asyncio.sleep(0.25)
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
    from support import AckModelProvider, make_scheduler_deps

    from nika.watches import WatchRunner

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
