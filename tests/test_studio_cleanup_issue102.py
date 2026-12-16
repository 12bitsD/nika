"""Studio cleanup, automation classification, and history metadata (#102)."""

from __future__ import annotations

import asyncio
import json
import socket
import sqlite3
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
import websockets

from nika.im.feishu import FeishuAdapter
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import STATIC_URI as _STATIC
from tests.support import init_git_repo
from tests.support.browser import chromium_bin


class _NoopSched:
    _deps = type("D", (), {"memory_dir": None})()


class _PlanControlSched(_NoopSched):
    def __init__(self, ledger: NikaLedger) -> None:
        self._ledger = ledger

    async def apply_control(self, action: Any) -> dict[str, Any]:
        mode = "plan" if action.target == "plan" else "normal"
        await self._ledger.set_thread_execution_mode(action.thread_key, mode)
        return {"ok": True, "action": "plan", "execution_mode": mode}


def _make_app(ledger: NikaLedger, mem: Path | None = None) -> Any:
    auth = SingleUserAuth.from_plaintext("pw")
    sched = _PlanControlSched(ledger)
    return create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=sched,  # type: ignore[arg-type]
                allowlist=frozenset({"ou_owner"}),
            ),
            auth=auth,
            ledger=ledger,
            scheduler=sched,  # type: ignore[arg-type]
            memory_dir=mem,
        )
    )


async def _login(client: httpx.AsyncClient) -> None:
    r = await client.post("/auth/login", json={"password": "pw"})
    client.cookies.set("nika_session", r.cookies["nika_session"])


def test_studio_removes_starters_and_cron_pocket_source_tabs() -> None:
    root = Path(__file__).resolve().parents[1] / "src" / "nika" / "web" / "static"
    html = (root / "index.html").read_text(encoding="utf-8")
    assert 'id="guideFocusBtn"' not in html
    assert 'id="mStarterList"' not in html
    assert "快捷指令" not in html
    for keep in (
        'id="mobileGuide"',
        'id="mSpecSel"',
        'id="mWsInput"',
        'id="mThemeList"',
    ):
        assert keep in html
    bindings = (root / "bindings.js").read_text(encoding="utf-8")
    assert "guideFocusBtn" not in bindings
    store = (root / "store.js").read_text(encoding="utf-8")
    assert "export const STARTERS" not in store
    assert "{ id: 'cron', label: '定时' }" not in store
    assert "{ id: 'pocket', label: 'Pocket' }" not in store


@pytest.mark.asyncio
async def test_dashboard_dynamic_specialists_consult_exclusion_and_bj_today(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "dash.db")
    now_bj = datetime.now(UTC).timestamp() + 8 * 3600
    bj_date = datetime.fromtimestamp(now_bj, UTC).strftime("%Y-%m-%d")
    # 16:30 UTC is already the next calendar day in UTC+8.
    bj_dt = datetime.strptime(bj_date, "%Y-%m-%d").replace(tzinfo=UTC)
    ts_bj_today = (bj_dt.timestamp() - 3600)
    created_iso = datetime.fromtimestamp(ts_bj_today, UTC).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    day_utc = created_iso[:10]
    raw = sqlite3.connect(tmp_path / "dash.db")
    raw.execute(
        "INSERT INTO usage_stats(day_utc, specialist, provider_name, model_id, "
        "input_tokens, output_tokens, cached_tokens, est_cost_usd, created_at) "
        "VALUES (?, 'wish', 'p', 'm', 1200, 300, 0, 0.05, ?), "
        "(?, 'main', 'p', 'm', 500, 100, 0, 0.01, ?)",
        (day_utc, created_iso, day_utc, created_iso),
    )
    for tid, spec, kind, status in (
        ("t_ing", "main", "ingress", "done"),
        ("t_con", "main", "consult", "done"),
        ("t_wish", "wish", "ingress", "done"),
    ):
        raw.execute(
            "INSERT INTO tasks(task_id, session_id, thread_key, kind, "
            "specialist, depth, status, prompt, created_at, updated_at) "
            "VALUES (?, 's1', 'web:t1', ?, ?, 0, ?, 'hello', ?, ?)",
            (tid, kind, spec, status, created_iso, created_iso),
        )
    raw.commit()
    raw.close()
    app = _make_app(ledger)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await _login(client)
            r = await client.get("/api/dashboard?include_memory=0")
            assert r.status_code == 200
            payload = r.json()
            assert "memory" not in payload
            ov = payload["overview"]
            assert ov["total_tasks"] == 2
            assert ov["today_bj_date"] == bj_date
            assert ov["today_bj_input_tokens"] == 1700
            assert ov["today_bj_output_tokens"] == 400
            specs = {s["specialist"]: s for s in payload["specialists"]}
            assert "wish" in specs
            assert specs["wish"]["input_tokens"] == 1200
            assert specs["main"]["tasks_total"] == 1
    finally:
        await ledger.close()


@pytest.mark.asyncio
async def test_dashboard_memory_on_demand_reports_truncation(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "mem.db")
    mem = tmp_path / "memory"
    files = {"MEMORY.md": "# Title\n" + ("x" * 40000) + "\nTAIL_MARKER\n"}
    for i in range(35):
        files[f"topics/t{i:02d}.md"] = f"# Topic {i}\nbody\n"
    init_git_repo(mem, files)
    app = _make_app(ledger, mem)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await _login(client)
            r = await client.get("/api/dashboard/memory")
            assert r.status_code == 200
            m = r.json()["memory"]
            assert m["global_truncated"] is True
            assert "TAIL_MARKER" not in m["global_memory"]
            assert m["topics_truncated"] is True
            assert m["total_topics"] == 35
            assert len(m["topics"]) == 30
    finally:
        await ledger.close()


@pytest.mark.asyncio
async def test_watches_api_enriches_without_n_plus_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = NikaLedger(tmp_path / "w.db")
    rec = await ledger.create_schedule(
        kind="cron",
        expr="30 13 * * *",
        prompt="daily review",
        target_source="feishu_dm",
        next_run_at="2026-12-12T13:30:00Z",
    )
    sid = rec.schedule_id
    w = await ledger.get_watch(f"watch_{sid}")
    assert w is not None
    # Simulate a schedule suspended waiting on approval (next_check_at NULL).
    await ledger.update_watch_state(w.watch_id, "need_decision")
    raw = sqlite3.connect(tmp_path / "w.db")
    for i in range(4):
        raw.execute(
            "INSERT INTO tasks(task_id, session_id, thread_key, kind, "
            "specialist, depth, status, prompt, created_at, updated_a"
            "t, watch_id) "
            "VALUES (?, 's', ?, 'ingress', 'main', 0, 'done', ?, ?, ?, ?)",
            (
                f"tr_{i}",
                w.owner_thread_key,
                f"run {i}",
                f"2026-12-1{i}T13:30:00Z",
                f"2026-12-1{i}T13:31:00Z",
                w.watch_id,
            ),
        )
    raw.commit()
    raw.close()

    calls = 0
    orig_get_task = ledger.get_task

    async def _counting_get_task(task_id: str) -> Any:
        nonlocal calls
        calls += 1
        return await orig_get_task(task_id)

    monkeypatch.setattr(ledger, "get_task", _counting_get_task)
    app = _make_app(ledger)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await _login(client)
            r = await client.get("/api/watches")
            assert r.status_code == 200
            assert calls == 0, f"N+1 get_task calls: {calls}"
            item = next(
                x for x in r.json()["watches"] if x["watch_id"] == w.watch_id
            )
            assert item["kind"] == "schedule"
            assert item["schedule_kind"] == "cron"
            assert item["cron_expr"] == "30 13 * * *"
            assert item["display_next_at"], item
            assert item["owner_thread_key"] == f"cron:{sid}"
            assert [x["task_id"] for x in item["recent_runs"]] == [
                "tr_3",
                "tr_2",
                "tr_1",
            ]
            # Active approval wait must refuse physical delete.
            blocked = await client.delete(f"/api/watches/{w.watch_id}")
            assert blocked.status_code == 409
            await ledger.update_watch_state(w.watch_id, "done")
            ok = await client.delete(f"/api/watches/{w.watch_id}")
            assert ok.status_code == 200 and ok.json()["ok"] is True
            assert await ledger.get_watch(w.watch_id) is None
            missing = await client.delete(f"/api/watches/{w.watch_id}")
            assert missing.status_code == 404
    finally:
        await ledger.close()


@pytest.mark.asyncio
async def test_history_returns_thread_metadata_for_archived_cron_thread(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "h.db")
    tk = "cron:sched_test102"
    await ledger.ensure_thread(tk, "cron")
    raw = sqlite3.connect(tmp_path / "h.db")
    raw.execute(
        "UPDATE threads SET custom_title = ? WHERE thread_key = ?",
        ("每日复盘定时", tk),
    )
    raw.commit()
    raw.close()
    await ledger.archive_thread(tk)
    app = _make_app(ledger)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await _login(client)
            r = await client.get(f"/api/threads/{tk}/history")
            assert r.status_code == 200
            body = r.json()
            th = body.get("thread") or {}
            assert th.get("thread_key") == tk
            assert th.get("title") == "每日复盘定时"
            assert th.get("source") == "cron"
            assert th.get("archived_at")
    finally:
        await ledger.close()


def test_dashboard_automation_filters_live_status_runs_and_delete() -> None:
    from tests.support import run_web_module

    out = run_web_module(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "const calls = [];\n"
        "let navigated = '';\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false, setMobilePage: () => {},\n"
        "  onNavigateThread: (tk) => { navigated = tk; },\n"
        "  api: async (url, opt = {}) => {\n"
        "    calls.push({ url, method: opt.method || 'GET' });\n"
        "    if (opt.method === 'DELETE') return { ok: true, status: "
        "200, json: async () => ({ ok: true }) };\n"
        "    if (url === '/api/watches') return { ok: true, json: asy"
        "nc () => ({ watches: [\n"
        "      { watch_id: 'watch_sched_1', kind: 'schedule', schedul"
        "e_kind: 'cron', cron_expr: '30 13 * * *',\n"
        "        name: '每日复盘', state: 'sleeping', live_status: 'runni"
        "ng', display_next_at: '2099-01-02T13:30:00Z',\n"
        "        owner_thread_key: 'cron:sched_1', target_source: 'fe"
        "ishu_dm', group_id: 'g1', group_name: '巡检',\n"
        "        recent_runs: [{ task_id: 'tr1', thread_key: 'cron:sc"
        "hed_1', status: 'done', created_at: '2026-12-12T13:30:00Z', "
        "title: '复盘完成' }] },\n"
        "      { watch_id: 'watch_once_old', kind: 'schedule', schedu"
        "le_kind: 'once', name: '旧换卡',\n"
        "        state: 'done', live_status: 'done', owner_thread_key"
        ": 'cron:old', target_source: 'web' },\n"
        "      { watch_id: 'watch_gh', kind: 'watch', name: 'GitHub 巡"
        "检', state: 'sleeping', live_status: 'sleeping',\n"
        "        owner_thread_key: 'watch:watch_gh', target_source: '"
        "web', group_id: 'g2', group_name: '仓库' },\n"
        "    ] }) };\n"
        "    return { ok: true, json: async () => ({ overview: {}, us"
        "age_daily: [], specialists: [],\n"
        "      groups: [{ group_id: 'g1', name: '巡检' }, { group_id: '"
        "g2', name: '仓库' }] }) };\n"
        "  },\n"
        "});\n"
        "dash.opened = true;\n"
        "await dash.refresh(true);\n"
        "dash.switchTab('watches');\n"
        "const body = fakeDoc.getElementById('dashboardBody');\n"
        "const cardNames = () => body.querySelectorAll('.dash-watch-n"
        "ame').map((n) => n.textContent);\n"
        "const initialCards = cardNames();\n"
        "const runningBadge = body.querySelectorAll('.st-running').ma"
        "p((n) => n.textContent).join('');\n"
        "const hasCron = body.textContent.includes('30 13 * * *');\n"
        "const hasSchedRawJson = Boolean(body.querySelector('.dash-wa"
        "tch-card[data-kind=\"schedule\"] .dash-watch-json'));\n"
        "dash.automationFilters = { ...dash.automationFilters, status"
        ": 'done' };\n"
        "dash.renderBody();\n"
        "const delBtn = body.querySelectorAll('button').find((b) => b"
        ".textContent === '删除');\n"
        "if (delBtn) await delBtn.onclick();\n"
        "dash.automationFilters = { ...dash.automationFilters, status"
        ": 'active', target: 'feishu_dm' };\n"
        "dash.renderBody();\n"
        "const feishuCards = cardNames();\n"
        "dash.automationFilters = { ...dash.automationFilters, target"
        ": 'all', group: 'g2' };\n"
        "dash.renderBody();\n"
        "const groupCards = cardNames();\n"
        "dash.automationFilters = { ...dash.automationFilters, group:"
        " '', status: 'running' };\n"
        "dash.renderBody();\n"
        "const runningCards = cardNames();\n"
        "clearInterval(dash.timer);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  initialCards, runningBadge, hasCron, hasSchedRawJson, calls,\n"
        "  feishuCards, groupCards, runningCards, navigated,\n"
        "  dashUrl: calls.find((c) => c.url.startsWith('/api/dashboar"
        "d'))?.url || '',\n"
        "}));"
    )
    assert "每日复盘" in out["initialCards"]
    assert "旧换卡" not in out["initialCards"]
    assert "运行中" in out["runningBadge"]
    assert out["hasCron"] is True
    assert out["hasSchedRawJson"] is False
    assert out["feishuCards"] == ["每日复盘"]
    assert out["groupCards"] == ["GitHub 巡检"]
    assert out["runningCards"] == ["每日复盘"]
    assert "include_memory=0" in out["dashUrl"]
    assert any(
        c["method"] == "DELETE" and c["url"] == "/api/watches/watch_once_old"
        for c in out["calls"]
    )


def test_dashboard_target_patch_refresh_race_and_memory_lazy() -> None:
    from tests.support import run_web_module

    out = run_web_module(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "let watches = [\n"
        "  { watch_id: 'w1', name: 'A', state: 'sleeping', target_sou"
        "rce: 'web' },\n"
        "  { watch_id: 'w2', name: 'B', state: 'sleeping', target_sou"
        "rce: 'feishu_dm' },\n"
        "];\n"
        "let releasePatch = null;\n"
        "const memCalls = [];\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false, setMobilePage: () => {},\n"
        "  api: async (url, opt = {}) => {\n"
        "    if (opt.method === 'PATCH') {\n"
        "      await new Promise((r) => { releasePatch = r; });\n"
        "      const body = JSON.parse(opt.body);\n"
        "      watches = watches.map((w) => w.watch_id === 'w1' ? { ."
        "..w, target_source: body.target_source } : w);\n"
        "      return { ok: true, json: async () => ({ ok: true, watc"
        "h: watches[0] }) };\n"
        "    }\n"
        "    if (url === '/api/watches') return { ok: true, json: asy"
        "nc () => ({ watches: watches.map((w) => ({ ...w })) }) };\n"
        "    if (url === '/api/dashboard/memory') {\n"
        "      memCalls.push(url);\n"
        "      return { ok: true, json: async () => ({ memory: { glob"
        "al_memory: '[jump](#sec)\\n## sec', global_truncated: true, "
        "topics: [], topics_truncated: false, total_topics: 0 } }) };"
        "\n"
        "    }\n"
        "    return { ok: true, json: async () => ({ overview: {}, us"
        "age_daily: [], specialists: [] }) };\n"
        "  },\n"
        "});\n"
        "dash.opened = true;\n"
        "await dash.refresh(true);\n"
        "dash.switchTab('watches');\n"
        "const sel = fakeDoc.createElement('select');\n"
        "sel.value = 'feishu_dm';\n"
        "const hint = fakeDoc.createElement('div');\n"
        "const patchP = dash.changeWatchTarget(dash.watches[0], sel, hint);\n"
        "await dash.refresh(true);\n"
        "releasePatch();\n"
        "await patchP;\n"
        "const summaryAfterPatch = dash.notifyCountsEl ? dash.notifyC"
        "ountsEl.textContent : '';\n"
        "dash.switchTab('memory');\n"
        "await new Promise((r) => setTimeout(r, 10));\n"
        "const body = fakeDoc.getElementById('dashboardBody');\n"
        "const anchorBlank = body.querySelectorAll('.dash-mem-markdow"
        "n a').some((a) => a.getAttribute('target') === '_blank');\n"
        "const hasTruncNotice = body.textContent.includes('截断');\n"
        "clearInterval(dash.timer);\n"
        "process.stdout.write(JSON.stringify({ summaryAfterPatch, mem"
        "Calls, anchorBlank, hasTruncNotice }));"
    )
    assert "飞书 2 · Web 0" in out["summaryAfterPatch"]
    assert len(out["memCalls"]) == 1
    assert out["anchorBlank"] is False
    assert out["hasTruncNotice"] is True


def test_history_thread_metadata_binds_title_for_offpage_cron_thread() -> None:
    from tests.support import run_web_module

    out = run_web_module(
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "import { threadStore } from '" + _STATIC + "thread_store.js';\n"
        "const model = new ThreadListModel();\n"
        "let handlers = null;\n"
        "const nav = new ThreadNavigator('cron:sched_x', {\n"
        "  doc: fakeDoc, model,\n"
        "  sidebar: { renderContainer: () => {} },\n"
        "  feed: { approvalId: '', activeTasks: new Set(), turns: new"
        " Map(), reset: () => {}, applyHistory: () => {}, applyEvent:"
        " () => {} },\n"
        "  session: { open: (tk, h) => { handlers = h; }, noteSeq: ()"
        " => {} },\n"
        "  composer: { activateThread: () => {} },\n"
        "  palette: { isOpen: () => false, close: () => {} },\n"
        "  api: async () => ({ ok: true, json: async () => ({}) }),\n"
        "  setMobilePage: () => {},\n"
        "});\n"
        "globalThis.history = { replaceState: () => {} };\n"
        "nav.open('cron:sched_x');\n"
        "handlers.onHistory({ turns: [], events: [], thread: { thread"
        "_key: 'cron:sched_x', title: '每日复盘定时', custom_title: '每日复盘定时"
        "', source: 'cron', archived_at: '2026-12-12T00:00:00Z' } });"
        "\n"
        "process.stdout.write(JSON.stringify({\n"
        "  title: model.titleFor('cron:sched_x'),\n"
        "  archived: Boolean(model.byKey.get('cron:sched_x')?.archived_at),\n"
        "  bound: Boolean(threadStore.entries.get('cron:sched_x')?.row),\n"
        "}));"
    )
    assert out["title"] == "每日复盘定时"
    assert out["archived"] is True
    assert out["bound"] is True


@pytest.mark.asyncio
async def test_watches_recent_runs_redacted_and_atomic_delete_guards(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "guard.db")
    rec = await ledger.create_schedule(
        kind="cron",
        expr="0 9 * * *",
        prompt="curl -H 'Authorization: Bearer abcdefghijklmnop'",
        next_run_at="2099-01-01T09:00:00Z",
    )
    wid = f"watch_{rec.schedule_id}"
    raw = sqlite3.connect(tmp_path / "guard.db")
    raw.execute(
        "INSERT INTO tasks(task_id, session_id, thread_key, kind, "
        "specialist, depth, status, prompt, created_at, updated_at, watch_id) "
        "VALUES ('tr_sec', 's', ?, 'ingress', 'main', 0, 'done', ?, "
        "'2026-12-12T09:00:00Z', '2026-12-12T09:01:00Z', ?)",
        (
            f"cron:{rec.schedule_id}",
            "check " + ("ghp_" + "1234567890abcdefghij"),
            wid,
        ),
    )
    raw.commit()
    raw.close()
    app = _make_app(ledger)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await _login(client)
            r = await client.get("/api/watches")
            assert r.status_code == 200
            item = next(x for x in r.json()["watches"] if x["watch_id"] == wid)
            assert "ghp_" not in item["recent_runs"][0]["title"]
            assert "[REDACTED]" in item["recent_runs"][0]["title"]
            # Sleeping recurring schedule must NOT be physically deletable.
            sleeping = await client.delete(f"/api/watches/{wid}")
            assert sleeping.status_code == 409
            # Paused watch with an open thread task must also refuse delete.
            await ledger.update_watch_state(wid, "paused")
            raw2 = sqlite3.connect(tmp_path / "guard.db")
            raw2.execute(
                "UPDATE tasks SET status = 'running' WHERE task_id = 'tr_sec'"
            )
            raw2.commit()
            raw2.close()
            busy = await client.delete(f"/api/watches/{wid}")
            assert busy.status_code == 409
            raw3 = sqlite3.connect(tmp_path / "guard.db")
            raw3.execute(
                "UPDATE tasks SET status = 'done' WHERE task_id = 'tr_sec'"
            )
            raw3.commit()
            raw3.close()
            done = await client.delete(f"/api/watches/{wid}")
            assert done.status_code == 200
    finally:
        await ledger.close()


def test_dashboard_once_status_buckets_and_patch_rollback_latest_ref() -> None:
    from tests.support import run_web_module

    out = run_web_module(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "let watches = [{ watch_id: 'w1', name: 'A', state: 'sleeping"
        "', target_source: 'feishu_dm' }];\n"
        "let failPatch = true;\n"
        "let releasePatch = null;\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false, setMobilePage: () => {},\n"
        "  api: async (url, opt = {}) => {\n"
        "    if (opt.method === 'PATCH') {\n"
        "      await new Promise((r) => { releasePatch = r; });\n"
        "      if (failPatch) return { ok: false, status: 500, json: "
        "async () => ({ error: 'boom' }) };\n"
        "      const body = JSON.parse(opt.body);\n"
        "      watches = watches.map((w) => ({ ...w, target_source: b"
        "ody.target_source }));\n"
        "      return { ok: true, json: async () => ({ ok: true, watc"
        "h: watches[0] }) };\n"
        "    }\n"
        "    if (url === '/api/watches') return { ok: true, json: asy"
        "nc () => ({ watches: watches.map((w) => ({ ...w })) }) };\n"
        "    return { ok: true, json: async () => ({ overview: {}, us"
        "age_daily: [], specialists: [] }) };\n"
        "  },\n"
        "});\n"
        "dash.opened = true;\n"
        "await dash.refresh(true);\n"
        "dash.switchTab('watches');\n"
        "const sel = fakeDoc.createElement('select');\n"
        "sel.value = 'web';\n"
        "const p = dash.changeWatchTarget(dash.watches[0], sel, fakeD"
        "oc.createElement('div'));\n"
        "await dash.refresh(true);\n"
        "releasePatch();\n"
        "await p;\n"
        "const domSel = dash.watchListEl.querySelectorAll('.dash-watc"
        "h-target')[0];\n"
        "const rollbackValue = domSel.value;\n"
        "const rollbackCounts = dash.notifyCountsEl.textContent;\n"
        "dash.watches = [\n"
        "  { watch_id: 'o1', kind: 'schedule', schedule_kind: 'once',"
        " name: 'once运行中', state: 'done', live_status: 'running' },\n"
        "  { watch_id: 'o2', kind: 'schedule', schedule_kind: 'once',"
        " name: 'once已失败', state: 'done', live_status: 'done', recent"
        "_runs: [{ status: 'failed' }] },\n"
        "  { watch_id: 'o3', kind: 'schedule', schedule_kind: 'once',"
        " name: 'once已完成', state: 'done', live_status: 'done', recent"
        "_runs: [{ status: 'done' }] },\n"
        "];\n"
        "const namesFor = (status) => {\n"
        "  dash.automationFilters = { kind: 'all', status, target: 'a"
        "ll', group: '', q: '' };\n"
        "  return dash.filteredWatches().map((w) => w.name);\n"
        "};\n"
        "clearInterval(dash.timer);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  rollbackValue, rollbackCounts,\n"
        "  active: namesFor('active'), done: namesFor('done'), failed"
        ": namesFor('failed'),\n"
        "}));"
    )
    assert out["rollbackValue"] == "feishu_dm"
    assert "飞书 1 · Web 0" in out["rollbackCounts"]
    assert "once运行中" in out["active"]
    assert out["done"] == ["once已完成"]
    assert out["failed"] == ["once已失败"]


def _spawn_cdp_chromium(profile: Path) -> tuple[subprocess.Popen[bytes], str]:
    proc = subprocess.Popen(
        [
            chromium_bin() or "chromium",
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--window-size=1440,900",
            "--remote-debugging-port=0",
            "--user-data-dir=" + str(profile),
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    ver_file = profile / "DevToolsActivePort"
    ws_url = ""
    for _ in range(300):
        if ver_file.exists():
            lines = ver_file.read_text().splitlines()
            if len(lines) >= 2:
                ws_url = f"ws://127.0.0.1:{lines[0]}{lines[1]}"
                break
        time.sleep(0.05)
    if not ws_url:
        proc.kill()
        proc.wait()
    return proc, ws_url


@pytest.mark.skipif(
    chromium_bin() is None, reason="chromium missing"
)
@pytest.mark.asyncio
async def test_studio_automation_real_chromium_filter_delete_and_new_watch(
    tmp_path: Path,
) -> None:
    from tests.test_dashboard import _CdpClient

    ledger = NikaLedger(tmp_path / "cdp.db")
    await ledger.create_schedule(
        kind="cron",
        expr="30 13 * * *",
        prompt="每日复盘",
        next_run_at="2099-01-01T13:30:00Z",
    )
    await ledger.create_watch(
        owner_thread_key="watch:ended",
        name="旧换卡任务",
        goal="ended once",
        state="done",
    )
    app = _make_app(ledger)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(cfg)
    serve_task = asyncio.create_task(server.serve())
    proc, ws_url = await asyncio.to_thread(
        _spawn_cdp_chromium, tmp_path / "chrome"
    )
    try:
        for _ in range(300):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert ws_url
        async with websockets.connect(ws_url, max_size=20_000_000) as ws:
            cdp = _CdpClient(ws)
            targets = await cdp.cmd("Target.getTargets")
            page = next(
                t for t in targets["targetInfos"] if t["type"] == "page"
            )
            sess = (
                await cdp.cmd(
                    "Target.attachToTarget",
                    {"targetId": page["targetId"], "flatten": True},
                )
            )["sessionId"]

            async def seval(expr: str) -> Any:
                cdp.seq += 1
                mid = cdp.seq
                await ws.send(
                    json.dumps(
                        {
                            "id": mid,
                            "sessionId": sess,
                            "method": "Runtime.evaluate",
                            "params": {
                                "expression": expr,
                                "returnByValue": True,
                                "awaitPromise": True,
                            },
                        }
                    )
                )
                while True:
                    raw = await asyncio.wait_for(ws.recv(), timeout=15)
                    msg = json.loads(raw)
                    if msg.get("method") == "Runtime.exceptionThrown":
                        det = msg["params"]["exceptionDetails"]
                        cdp.exceptions.append(str(det))
                    if msg.get("id") == mid:
                        res = msg.get("result", {})
                        if "exceptionDetails" in res:
                            raise AssertionError(res["exceptionDetails"])
                        return res.get("result", {}).get("value")

            await seval("void 0")
            await seval(f"location.href = 'http://127.0.0.1:{port}/'")
            for _ in range(300):
                if await seval("document.readyState === 'complete'"):
                    break
                await asyncio.sleep(0.05)
            await seval(
                "fetch('/auth/login', {method: 'POST', "
                "headers: {'Content-Type': 'application/json'}, "
                "body: JSON.stringify({password: 'pw'})}).then((r) => r.json())"
            )
            await seval("location.reload()")
            for _ in range(300):
                ok = await seval(
                    "Boolean(document.getElementById('dashboardBtn')"
                    " && !document.getElementById('appView')"
                    ".classList.contains('hidden'))"
                )
                if ok:
                    break
                await asyncio.sleep(0.05)
            await seval("document.getElementById('dashboardBtn').click()")
            for _ in range(300):
                if await seval(
                    "Boolean(document.querySelector('#dashboardBody ."
                    "dash-kpi-grid'))"
                ):
                    break
                await asyncio.sleep(0.05)
            await seval(
                "[...document.querySelectorAll('#dashTabs .dash-tab')]"
                ".find((b) => b.textContent.trim() === '自动化').click()"
            )
            for _ in range(300):
                if await seval(
                    "Boolean(document.querySelector('#dashboardBody ."
                    "dash-filter-types'))"
                ):
                    break
                await asyncio.sleep(0.05)
            await seval(
                "[...document.querySelectorAll('.dash-filter-types button')]"
                ".find((b) => b.textContent.includes('定时提醒')).click()"
            )
            for _ in range(300):
                if await seval(
                    "[...document.querySelectorAll('#dashboardBody button')]"
                    ".some((b) => b.textContent.includes('＋ 新建盯盘'))"
                    " && !document.querySelector('#dashboardBody .dash-empty')"
                ):
                    break
                await asyncio.sleep(0.05)
            sched_names = await seval(
                "[...document.querySelectorAll('#dashboardBody .dash-"
                "watch-name')]"
                ".map((n) => n.textContent)"
            )
            await seval(
                "[...document.querySelectorAll('#dashboardBody button')]"
                ".find((b) => b.textContent.includes('＋ 新建盯盘')).click()"
            )
            composer_val = await seval(
                "document.getElementById('msgInput').value"
            )
            for _ in range(100):
                plan_mode_label = await seval(
                    "document.getElementById('modeBtn')?.textContent || ''"
                )
                if plan_mode_label == "计划模式":
                    break
                await asyncio.sleep(0.05)
            await seval("document.getElementById('dashboardBtn').click()")
            for _ in range(300):
                ready = await seval(
                    "Boolean(document.querySelector('#dashboardBody ."
                    "dash-kpi-grid'))"
                )
                if ready:
                    break
                await asyncio.sleep(0.05)
            await seval(
                "[...document.querySelectorAll('#dashTabs .dash-tab')]"
                ".find((b) => b.textContent.trim() === '自动化').click()"
            )
            for _ in range(300):
                if await seval(
                    "Boolean(document.querySelector('#dashboardBody ."
                    "dash-filter-types'))"
                ):
                    break
                await asyncio.sleep(0.05)
            await seval(
                "[...document.querySelectorAll('.dash-filter-types button')]"
                ".find((b) => b.textContent.includes('全部')).click()"
            )
            for _ in range(300):
                if await seval(
                    "Boolean(document.querySelector('[data-filter-key=\"status\"]'))"
                ):
                    break
                await asyncio.sleep(0.05)
            await seval(
                "(() => { const s = document.querySelector('[data-fil"
                "ter-key=\"status\"]');"
                " s.value = 'done'; s.dispatchEvent(new Event('change')); })()"
            )
            await seval("window.confirm = () => true")
            for _ in range(300):
                has_del = await seval(
                    "[...document.querySelectorAll('#dashboardBody button')]"
                    ".some((b) => b.textContent.trim() === '删除')"
                )
                if has_del:
                    break
                await asyncio.sleep(0.05)
            await seval(
                "[...document.querySelectorAll('#dashboardBody button')]"
                ".find((b) => b.textContent.trim() === '删除').click()"
            )
            for _ in range(300):
                still_there = await seval(
                    "[...document.querySelectorAll('#dashboardBody .d"
                    "ash-watch-name')]"
                    ".some((n) => n.textContent === '旧换卡任务')"
                )
                if not still_there:
                    break
                await asyncio.sleep(0.05)
            after_delete = await seval(
                "[...document.querySelectorAll('#dashboardBody .dash-"
                "watch-name')]"
                ".map((n) => n.textContent)"
            )
            assert sched_names == ["每日复盘"]
            # #112 M3: avoid '/plan ' prefix (SlashCommandRouter swallows
            # '/plan <goal>' and only toggles mode). Prefill plain goal
            # text while switching the session into Plan mode.
            assert composer_val.startswith("帮我新建一个盯盘")
            assert not composer_val.startswith("/plan")
            assert plan_mode_label == "计划模式"
            assert "旧换卡任务" not in after_delete
            assert cdp.exceptions == [], cdp.exceptions
    finally:
        proc.kill()
        await asyncio.to_thread(proc.wait)
        server.should_exit = True
        await serve_task
        await ledger.close()
