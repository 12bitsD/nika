"""Milestone 3 (#112): Studio command center UI & unified retrieval."""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import sqlite3
import subprocess
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import uvicorn
import websockets

from nika.im.feishu import FeishuAdapter
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module
from tests.support.browser import chromium_bin


def test_overview_summary_action_queue_budget_and_etag_304_poll() -> None:
    out = run_web_module(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "const calls = [];\n"
        "const navCalls = [];\n"
        "let summaryEtag = 'v1';\n"
        "let summaryCalls = 0;\n"
        "const summary = {\n"
        "  today: { input_tokens: 10000, output_tokens: 2000,\n"
        "    cached_tokens: 8000, est_cost_usd: 1.25, total_calls: 12,\n"
        "    error_calls: 2, cache_hit_rate: 0.8 },\n"
        "  budget: { daily_warn_usd: 1.0, ratio: 1.25, exceeded: true },\n"
        "  action_queue: {\n"
        "    need_decision: [{ task_id: 't_nd', thread_key: 'web:nd',\n"
        "      specialist: 'main', status: 'need_decision',\n"
        "      title: '批准清理计划', waiting_seconds: 725,\n"
        "      waiting_brief: '计划待批准' }],\n"
        "    recent_failures: [{ task_id: 't_fail', thread_key: 'web:f',\n"
        "      specialist: 'coder', status: 'failed', title: '跑测试失败',\n"
        "      error_summary: 'pytest rc=1' }],\n"
        "    active: [{ task_id: 't_run', thread_key: 'web:r',\n"
        "      specialist: 'eval', status: 'running', title: '评测中',\n"
        "      elapsed_seconds: 180 }],\n"
        "    abnormal_watches: [{ watch_id: 'w_bad', name: '巡检',\n"
        "      state: 'failed', consecutive_failures: 3 }],\n"
        "  },\n"
        "};\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  onNavigateThread: (tk, anchor) => navCalls.push({ tk, anchor }),\n"
        "  api: async (url, opt = {}) => {\n"
        "    calls.push(url);\n"
        "    if (url.startsWith('/api/dashboard/summary')) {\n"
        "      summaryCalls++;\n"
        "      if (opt.headers?.['If-None-Match'] === summaryEtag) {\n"
        "        return { ok: true, status: 304,\n"
        "          headers: { get: () => summaryEtag } };\n"
        "      }\n"
        "      return { ok: true, status: 200,\n"
        "        headers: { get: () => summaryEtag },\n"
        "        json: async () => summary };\n"
        "    }\n"
        "    if (url === '/api/watches') {\n"
        "      return { ok: true, json: async () => ({ watches: [\n"
        "        { watch_id: 'w_bad', name: '巡检', state: 'failed',\n"
        "          consecutive_failures: 3, kind: 'watch' }] }) };\n"
        "    }\n"
        "    if (url.startsWith('/api/dashboard/dreaming')) {\n"
        "      return { ok: true, json: async () => ({\n"
        "        status: { model_id: 'm-dream', hot_reload: true },\n"
        "        runs: [{ run_id: 'r1', status: 'ok', model_id: 'm-dream',\n"
        "          added_count: 3, updated_count: 1, archived_count: 2,\n"
        "          gate0_skipped: 4,\n"
        "          started_at: '2026-12-12T10:00:00Z' }] }) };\n"
        "    }\n"
        "    return { ok: true, json: async () => ({\n"
        "      overview: {}, usage_daily: [], specialists: [] }) };\n"
        "  },\n"
        "});\n"
        "dash.opened = true;\n"
        "await dash.refresh();\n"
        "const body = fakeDoc.getElementById('dashboardBody');\n"
        "const rows = body.querySelectorAll('.dash-action-row');\n"
        "const kpis = body.querySelectorAll('.dash-kpi');\n"
        "const exceeded = body.querySelectorAll('.is-exceeded').length;\n"
        "const bodyText = body.textContent;\n"
        "rows[0].onclick();\n"
        "let renders = 0;\n"
        "const origRender = dash.renderBody.bind(dash);\n"
        "dash.renderBody = (...a) => { renders++; return origRender(...a); };\n"
        "const before304 = calls.length;\n"
        "await dash.refresh(true);\n"
        "const after304Calls = calls.slice(before304);\n"
        "clearInterval(dash.timer);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  actionCount: rows.length, kpiCount: kpis.length, exceeded,\n"
        "  bodyText, navCalls, renders, after304Calls, summaryCalls,\n"
        "}));"
    )
    assert out["actionCount"] == 3
    assert out["kpiCount"] == 4
    assert out["exceeded"] >= 1
    assert "12 分钟" in out["bodyText"]
    assert "计划待批准" in out["bodyText"]
    assert "pytest rc=1" in out["bodyText"]
    assert "异常自动化 (1)" in out["bodyText"]
    assert out["navCalls"] == [
        {
            "tk": "web:nd",
            "anchor": {
                "task_id": "t_nd",
                "turn": 0,
                "event_seq": 0,
                "specialist": "main",
            },
        }
    ]
    assert out["renders"] == 0
    assert out["after304Calls"] == ["/api/dashboard/summary?tz_offset_min=480"]


def test_usage_filters_stacked_chart_unlinked_and_trace_waterfall() -> None:
    out = run_web_module(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "const urls = [];\n"
        "const usage = {\n"
        "  totals: { est_cost_usd: 2.5, total_tokens: 50000,\n"
        "    cached_tokens: 20000, total_calls: 10, error_calls: 1,\n"
        "    latency_p50: 400, latency_p95: 900,\n"
        "    unlinked_cost: 0.42, unlinked_tokens: 9000 },\n"
        "  series: [{ day: '2026-12-12', est_cost_usd: 2.08,\n"
        "    total_tokens: 41000,\n"
        "    by_model: { 'm-a': {\n"
        "      est_cost_usd: 2.08, total_tokens: 41000 } } }],\n"
        "  rankings: {\n"
        "    models: [{ model_id: 'm-a', est_cost_usd: 2.08,\n"
        "      total_tokens: 41000, total_calls: 10, error_calls: 1 }],\n"
        "    specialists: [{ specialist: 'coder', est_cost_usd: 2.08,\n"
        "      total_tokens: 41000, total_calls: 10, error_calls: 1 }],\n"
        "    by_workspace: [{ workspace: '/repo', est_cost_usd: 2.08 }],\n"
        "    by_purpose: [{ purpose: 'inference', est_cost_usd: 2.08 }],\n"
        "  },\n"
        "};\n"
        "const tasks = { items: [{ task_id: 'task_top', thread_key: 'web:1',\n"
        "  specialist: 'coder', title: '重构看板', workspace: '/repo',\n"
        "  est_cost_usd: 1.5, total_tokens: 30000, calls: 9, error_calls: 1,\n"
        "  avg_ttft_ms: 320 }], unlinked_cost: 0.42, unlinked_tokens: 9000 };\n"
        "const trace = { items: [\n"
        "  { id: 1, model_id: 'm-a', purpose: 'inference', status: 'error',\n"
        "    error_kind: 'rate_limit', ttft_ms: 120, latency_ms: 850,\n"
        "    input_tokens: 5000, output_tokens: 100, est_cost_usd: 0.1 },\n"
        "] };\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  api: async (url) => {\n"
        "    urls.push(url);\n"
        "    if (url.startsWith('/api/dashboard/usage/tasks?')) {\n"
        "      return { ok: true, json: async () => tasks };\n"
        "    }\n"
        "    if (url.startsWith('/api/dashboard/usage/trace?')) {\n"
        "      return { ok: true, json: async () => trace };\n"
        "    }\n"
        "    if (url.startsWith('/api/dashboard/usage?')) {\n"
        "      return { ok: true, json: async () => usage };\n"
        "    }\n"
        "    if (url === '/api/watches') {\n"
        "      return { ok: true, json: async () => ({ watches: [] }) };\n"
        "    }\n"
        "    return { ok: true, json: async () => ({ overview: {} }) };\n"
        "  },\n"
        "});\n"
        "dash.opened = true;\n"
        "dash.data = { overview: {}, specialists: [] };\n"
        "dash.switchTab('specialists');\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "const body = fakeDoc.getElementById('dashboardBody');\n"
        "const unlinkedText =\n"
        "  body.querySelector('.dash-unlinked-note')?.textContent || '';\n"
        "const rankCards = body.querySelectorAll('.dash-rank-card');\n"
        "rankCards[0].onclick();\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "const taskRow = body.querySelector('.dash-usage-row');\n"
        "taskRow.onclick();\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "const wfText =\n"
        "  body.querySelector('.dash-trace-drawer')?.textContent || '';\n"
        "const tabLabels = fakeDoc.getElementById('dashTabs')\n"
        "  .querySelectorAll('.dash-tab').map((b) => b.textContent);\n"
        "clearInterval(dash.timer);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  unlinkedText, wfText, tabLabels, urls,\n"
        "  rankCount: rankCards.length,\n"
        "}));"
    )
    assert "用量与成本" in out["tabLabels"]
    assert "历史未关联明细" in out["unlinkedText"]
    assert out["rankCount"] >= 1
    assert any("models=m-a" in u for u in out["urls"])
    assert any("task_id=task_top" in u for u in out["urls"])
    assert "TTFT 120ms" in out["wfText"]
    assert "rate_limit" in out["wfText"]
    assert "打开会话定位" in out["wfText"]


def test_automation_budget_exhaustion_and_delete_409_message() -> None:
    out = run_web_module(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "const notices = [];\n"
        "const posts = [];\n"
        "globalThis.confirm = () => true;\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  notify: (m) => notices.push(m),\n"
        "  api: async (url, opt = {}) => {\n"
        "    if (opt.method === 'POST') {\n"
        "      posts.push({ url, body: JSON.parse(opt.body) });\n"
        "      return { ok: true, json: async () => ({ ok: true }) };\n"
        "    }\n"
        "    if (opt.method === 'DELETE') {\n"
        "      return { ok: false, status: 409,\n"
        "        json: async () => ({ error: 'watch_busy' }) };\n"
        "    }\n"
        "    if (url === '/api/watches') {\n"
        "      return { ok: true, json: async () => ({ watches: [\n"
        "        { watch_id: 'w1', name: '超限巡检', kind: 'watch',\n"
        "          state: 'need_decision', live_status: 'need_decision',\n"
        "          budget_exhausted: true, wake_count: 5, max_wakes: 5,\n"
        "          failure_summary: '预算已用尽' },\n"
        "        { watch_id: 'w_busy', name: '仍有任务在跑', kind: 'schedule',\n"
        "          schedule_kind: 'once', state: 'done',\n"
        "          live_status: 'done' },\n"
        "      ] }) };\n"
        "    }\n"
        "    return { ok: true, json: async () => ({ overview: {} }) };\n"
        "  },\n"
        "});\n"
        "dash.opened = true;\n"
        "await dash.refresh();\n"
        "dash.switchTab('watches');\n"
        "dash.automationFilters = {\n"
        "  ...dash.automationFilters, status: 'all' };\n"
        "dash.renderBody();\n"
        "const body = fakeDoc.getElementById('dashboardBody');\n"
        "const btns = body.querySelectorAll('button');\n"
        "const addBtn = btns.find((b) => b.textContent === '追加预算继续');\n"
        "const delBtn = btns.find((b) => b.textContent === '删除');\n"
        "await addBtn.onclick();\n"
        "await delBtn.onclick();\n"
        "clearInterval(dash.timer);\n"
        "process.stdout.write(JSON.stringify({ posts, notices }));"
    )
    assert out["posts"][0]["body"] == {
        "action": "add_budget",
        "add_wakes": 5,
        "add_token_budget": 50000,
    }
    assert any("仍有任务在跑" in n for n in out["notices"])


def test_memory_subviews_l0_meter_redirect_filter_and_safe_diff() -> None:
    out = run_web_module(
        f"import {{ DashboardController }} from '{_STATIC}dashboard.js';\n"
        "const dash = new DashboardController(fakeDoc, {\n"
        "  isMobile: () => false,\n"
        "  api: async (url) => {\n"
        "    if (url.startsWith('/api/dashboard/dreaming/diff')) {\n"
        "      return { ok: true, json: async () => ({\n"
        "        patch: '@@ -1 +1 @@\\n-old line\\n+<img src=x onerror=1>',\n"
        "        truncated: false }) };\n"
        "    }\n"
        "    if (url.startsWith('/api/dashboard/dreaming')) {\n"
        "      return { ok: true, json: async () => ({\n"
        "        status: { l0_bytes: 4096, l0_budget_bytes: 6144,\n"
        "          model_id: 'm-smart', active_alias: 'smart',\n"
        "          usable: true, hot_reload: true, domain_count: 2,\n"
        "          atom_count: 18 },\n"
        "        runs: [{ run_id: 'run1', status: 'ok', model_id: 'm-smart',\n"
        "          started_at: '2026-12-12T08:00:00Z', added_count: 2,\n"
        "          rejected_reasons: ['丢失数字限定词'] }],\n"
        "        conflicts: ['conflict: +20s vs +15s'],\n"
        "      }) };\n"
        "    }\n"
        "    if (url.startsWith('/api/dashboard/memory')) {\n"
        "      return { ok: true, json: async () => ({ memory: {\n"
        "        global_memory: '# L0\\nhello',\n"
        "        domains: [{ slug: 'sec', title: '安全红线',\n"
        "          content: '严禁改生产库' }],\n"
        "        topics: [\n"
        "          { slug: 'old_stub', title: '旧桩',\n"
        "            redirect: '../domains/sec.md' },\n"
        "          { slug: 'real_topic', title: '真实主题',\n"
        "            content: '真实内容' },\n"
        "        ],\n"
        "        skill_proposals: [{ title: '先跑红再转绿',\n"
        "          trigger: '修 bug', do_instead: '先复现失败' }],\n"
        "      } }) };\n"
        "    }\n"
        "    return { ok: true, json: async () => ({ overview: {} }) };\n"
        "  },\n"
        "});\n"
        "dash.opened = true;\n"
        "dash.data = { overview: {} };\n"
        "dash.switchTab('memory');\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "const body = fakeDoc.getElementById('dashboardBody');\n"
        "const navTitles = body.querySelectorAll('.dash-mem-item')\n"
        "  .map((b) => b.textContent);\n"
        "const meterText =\n"
        "  body.querySelector('.dash-l0-head')?.textContent || '';\n"
        "dash.switchMemoryView('runs');\n"
        "await new Promise((r) => setTimeout(r, 10));\n"
        "const diffBtn = body.querySelectorAll('button')\n"
        "  .find((b) => b.textContent === '查看 Diff');\n"
        "diffBtn.onclick();\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "const diffPre = body.querySelector('.dash-diff-pre');\n"
        "const addLines = diffPre.querySelectorAll('.diff-add')\n"
        "  .map((x) => x.textContent);\n"
        "const delLines = diffPre.querySelectorAll('.diff-del')\n"
        "  .map((x) => x.textContent);\n"
        "dash.switchMemoryView('conflicts');\n"
        "const conflictText = body.textContent;\n"
        "clearInterval(dash.timer);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  navTitles, meterText, addLines, delLines, conflictText,\n"
        "  diffHtml: diffPre.innerHTML,\n"
        "}));"
    )
    assert not any("旧桩" in t for t in out["navTitles"])
    assert any("真实主题" in t for t in out["navTitles"])
    assert any("技能提案 (1)" in t for t in out["navTitles"])
    assert "4096 / 6144 B" in out["meterText"]
    assert out["addLines"] == ["+<img src=x onerror=1>\n"]
    assert out["delLines"] == ["-old line\n"]
    assert "丢失数字限定词" in out["conflictText"]
    assert "conflict: +20s vs +15s" in out["conflictText"]


def test_model_settings_pricing_empty_preserves_and_zero_clears() -> None:
    out = run_web_module(
        f"import {{ ModelSettingsController }} from"
        f" '{_STATIC}model_settings.js';\n"
        "const puts = [];\n"
        "const ctl = new ModelSettingsController(fakeDoc, {}, {\n"
        "  api: async (url, opts = {}) => {\n"
        "    if (opts.method === 'PUT') {\n"
        "      puts.push(JSON.parse(opts.body));\n"
        "      return { ok: true, status: 200,\n"
        "        json: async () => ({ ok: true }) };\n"
        "    }\n"
        "    return { ok: true, status: 200, json: async () => ({\n"
        "      ok: true, default: 'pro',\n"
        "      providers: [{ name: 'p' }],\n"
        "      models: [{ alias: 'pro', model_id: 'm-pro', provider: 'p',\n"
        "        input_cost_per_1m: 3, output_cost_per_1m: 15,\n"
        "        cached_input_cost_per_1m: 0.3, priced: true }],\n"
        "    }) };\n"
        "  },\n"
        "});\n"
        "await ctl.refresh();\n"
        "ctl.edit({ alias: 'pro', model_id: 'm-pro', provider: 'p',\n"
        "  input_cost_per_1m: 3, output_cost_per_1m: 15 });\n"
        "await ctl.save();\n"
        "ctl.els.inputCost.value = '0';\n"
        "ctl.els.outputCost.value = '12.5';\n"
        "await ctl.save();\n"
        "ctl.els.outputCost.value = '-2';\n"
        "await ctl.save();\n"
        "const errText = ctl.els.status.textContent;\n"
        "process.stdout.write(JSON.stringify({ puts, errText }));"
    )
    assert len(out["puts"]) == 2
    assert "input_cost_per_1m" not in out["puts"][0]
    assert "output_cost_per_1m" not in out["puts"][0]
    assert out["puts"][1]["input_cost_per_1m"] == 0
    assert out["puts"][1]["output_cost_per_1m"] == 12.5
    assert "cached_input_cost_per_1m" not in out["puts"][1]
    assert "非负数字" in out["errText"]


def test_palette_search_categories_ime_debounce_and_lagging() -> None:
    out = run_web_module(
        f"import {{ CommandPalette, SEARCH_DEBOUNCE_MS }} from"
        f" '{_STATIC}palette.js';\n"
        f"import {{ buildSearchPaletteItems }} from"
        f" '{_STATIC}palette_items.js';\n"
        "const searchOpts = [];\n"
        "const pal = new CommandPalette(fakeDoc, {\n"
        "  overlay: fakeDoc.createElement('div'),\n"
        "  input: fakeDoc.createElement('input'),\n"
        "  list: fakeDoc.createElement('div'),\n"
        "  slashMenu: fakeDoc.createElement('div'),\n"
        "}, {\n"
        "  commands: () => [], starterItems: () => [],\n"
        "  sessionItems: () => [],\n"
        "  getContext: () => ({ theme: 'amber', specialist: 'main' }),\n"
        "  searchMessages: async (q, opt) => {\n"
        "    searchOpts.push({ q, category: opt.category });\n"
        "    return {\n"
        "      hits: [\n"
        "        { kind: 'approval', specialist: 'coder',\n"
        "          approval_action: 'granted', thread_title: '发布审批',\n"
        "          occurred_at: '2026-12-12T10:00:00Z', source: 'feishu_dm',\n"
        "          snippet: 'granted deploy' },\n"
        "        { kind: 'user', specialist: 'main', thread_title: '普通提问',\n"
        "          snippet: 'deploy' },\n"
        "      ],\n"
        "      backlog: 2500,\n"
        "      lagging: true,\n"
        "    };\n"
        "  },\n"
        "  searchItems: (hits, q) =>\n"
        "    buildSearchPaletteItems(hits, q, () => {}),\n"
        "});\n"
        "pal.open('search');\n"
        "pal.els.input.value = 'deploy';\n"
        "pal._composing = true;\n"
        "await pal.searchGlobal('deploy');\n"
        "const countDuringIme = searchOpts.length;\n"
        "pal._composing = false;\n"
        "pal.setSearchCategory('approval');\n"
        "await new Promise((r) => setTimeout(r, 10));\n"
        "const items = pal.collectItems();\n"
        "const tabLabels = [...pal.els.searchTabs.children]\n"
        "  .map((b) => b.textContent);\n"
        "pal.close();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  debounce: SEARCH_DEBOUNCE_MS, countDuringIme,\n"
        "  searchOpts, tabLabels,\n"
        "  labels: items.map((i) => i.label),\n"
        "}));"
    )
    assert out["debounce"] == 180
    assert out["countDuringIme"] == 0
    assert out["tabLabels"] == ["全部", "消息", "附件与产物", "审批", "报错"]
    assert out["searchOpts"][-1]["category"] == "approval"
    assert any("审批·已批准" in x and "coder" in x for x in out["labels"])
    assert not any("普通提问" in x for x in out["labels"])
    assert any("积压 2500 条" in x for x in out["labels"])


def test_find_bar_reveal_anchor_direct_no_blind_paging() -> None:
    out = run_web_module(
        f"import {{ FindBar }} from '{_STATIC}find_bar.js';\n"
        "let earlierCalls = 0;\n"
        "let searchCalls = 0;\n"
        "let scrolled = 0;\n"
        "const turnRoot = fakeDoc.createElement('div');\n"
        "turnRoot.scrollIntoView = () => { scrolled++; };\n"
        "const view = {\n"
        "  root: turnRoot, body: turnRoot, ensureBody: () => {} };\n"
        "const feed = {\n"
        "  turns: new Map([['task_123', view]]),\n"
        "  oldestTurnId: () => 'old',\n"
        "  scroller: { pinned: true, runProgrammatic: (fn) => fn() },\n"
        "};\n"
        "const bar = new FindBar(\n"
        "  fakeDoc,\n"
        "  { root: fakeDoc.createElement('div') },\n"
        "  {\n"
        "    getFeed: () => feed,\n"
        "    getNav: () => ({\n"
        "      loadEarlier: async () => { earlierCalls++; } }),\n"
        "    getThreadKey: () => 'web:1',\n"
        "    loadEarlier: async () => { earlierCalls++; },\n"
        "    search: async () => { searchCalls++; return { hits: [] }; },\n"
        "    notify: () => {},\n"
        "  },\n"
        ");\n"
        "await bar.revealAnchor(\n"
        "  { thread_key: 'web:1', task_id: 'task_123' }, '');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  earlierCalls, searchCalls, scrolled }));"
    )
    assert out["earlierCalls"] == 0
    assert out["searchCalls"] == 0
    assert out["scrolled"] >= 1


class _NoopSched:
    _deps = type("D", (), {"memory_dir": None})()

    def __init__(self, ledger: NikaLedger | None = None) -> None:
        self._ledger = ledger

    async def apply_control(self, action: Any) -> dict[str, Any]:
        mode = "plan" if action.target == "plan" else "normal"
        if self._ledger is not None:
            await self._ledger.set_thread_execution_mode(
                action.thread_key, mode
            )
        return {"ok": True, "action": "plan", "execution_mode": mode}


def _spawn_chromium(profile: Path) -> tuple[subprocess.Popen[bytes], int]:
    import time

    proc = subprocess.Popen(
        [
            chromium_bin() or "chromium",
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--remote-debugging-port=0",
            "--user-data-dir=" + str(profile),
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    port_file = profile / "DevToolsActivePort"
    for _ in range(100):
        if port_file.exists():
            lines = port_file.read_text().splitlines()
            if len(lines) >= 2:
                return proc, int(lines[0])
        if proc.poll() is not None:
            raise RuntimeError("chromium exited early")
        time.sleep(0.05)
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait(timeout=5)
    raise RuntimeError("chromium devtools port timeout")


def _seed_memory_git(mem: Path) -> None:
    (mem / "domains").mkdir(parents=True)
    (mem / "MEMORY.md").write_text("# L0\n- 红线\n", encoding="utf-8")
    (mem / "domains" / "sec.md").write_text(
        "# 安全红线\n- 只读\n", encoding="utf-8"
    )
    for args in (
        ["git", "init", "-q", str(mem)],
        ["git", "-C", str(mem), "config", "user.email", "t@example.com"],
        ["git", "-C", str(mem), "config", "user.name", "Test"],
        ["git", "-C", str(mem), "add", "."],
        ["git", "-C", str(mem), "commit", "-q", "-m", "init"],
    ):
        subprocess.run(args, check=True)
    (mem / "domains" / "sec.md").write_text(
        "# 安全红线\n- 只读\n- 新增原子\n", encoding="utf-8"
    )
    for args in (
        ["git", "-C", str(mem), "add", "."],
        [
            "git",
            "-C",
            str(mem),
            "commit",
            "-q",
            "-m",
            "dream: digest 5 sessions",
        ],
    ):
        subprocess.run(args, check=True)


async def _reload_and_wait_app(cdp: Any) -> None:
    # Page.reload returns before navigation commits; polling only #appView can hit
    # the pre-reload document (where #appView is already visible) and drop clicks.
    prev_origin = await cdp.eval("performance.timeOrigin")
    await cdp.cmd("Page.reload")
    await cdp.wait_for(
        f"performance.timeOrigin !== {prev_origin!r}"
        " && document.readyState === 'complete'"
        " && !document.getElementById('appView').classList.contains('hidden')",
        max_wait=15.0,
    )


@pytest.mark.skipif(
    chromium_bin() is None, reason="chromium missing"
)
@pytest.mark.asyncio
async def test_command_center_real_chromium_desktop_and_mobile(
    tmp_path: Path,
) -> None:
    from tests.test_dashboard import _CdpClient

    mem = tmp_path / "memory"
    await asyncio.to_thread(_seed_memory_git, mem)

    db_path = tmp_path / "ui.db"
    ledger = NikaLedger(db_path)
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    day_utc = now[:10]
    await ledger.record_dreaming_run(
        run_id="run_ui_1", started_at=now, model_id="m-smart"
    )
    await ledger.finish_dreaming_run(
        "run_ui_1",
        status="ok",
        threads_scanned=5,
        added_count=2,
        updated_count=1,
        input_tokens=1200,
        output_tokens=300,
        est_cost_usd=0.02,
        latency_ms=1500,
    )
    raw = sqlite3.connect(db_path)
    try:
        raw.execute(
            "INSERT OR REPLACE INTO threads(thread_key, source, "
            "custom_title, focus_specialist, workspace, updated_at) "
            "VALUES ('web:cc1', 'web', '看板重构任务', 'coder', '/repo', ?)",
            (now,),
        )
        raw.execute(
            "INSERT INTO tasks(task_id, session_id, thread_key, kind, "
            "specialist, depth, status, prompt, created_at, updated_at) "
            "VALUES ('task_cc1', 'sess_cc1', 'web:cc1', 'ingress', 'coder', "
            "0, 'running', '重构看板前端', ?, ?)",
            (now, now),
        )
        raw.execute(
            "INSERT INTO usage_stats(day_utc, specialist, provider_name, "
            "model_id, input_tokens, output_tokens, cached_tokens, "
            "est_cost_usd, created_at, status, error_kind, ttft_ms, "
            "latency_ms, thread_key, task_id) VALUES "
            "(?, 'coder', 'prov', 'm-pro', 10000, 2000, 6000, 1.5, ?, "
            "'success', '', 180, 900, 'web:cc1', 'task_cc1'), "
            "(?, 'eval', 'prov', 'm-fast', 3000, 500, 0, 0.2, ?, "
            "'error', 'timeout', 0, 30000, 'web:cc1', 'task_cc1'), "
            "(?, '', '', '', 800, 100, 0, 0.05, ?, 'success', '', 100, "
            "300, '', '')",
            (day_utc, now, day_utc, now, day_utc, now),
        )
        raw.commit()
    finally:
        raw.close()

    auth = SingleUserAuth.from_plaintext("pw")
    sched = _NoopSched(ledger)
    app = create_http_app(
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
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    serve_task = asyncio.create_task(server.serve())
    proc, dbg_port = await asyncio.to_thread(
        _spawn_chromium, tmp_path / "chrome"
    )
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.05)
        import httpx

        ws_url = ""
        async with httpx.AsyncClient() as hc:
            for _ in range(100):
                try:
                    pages = (
                        await hc.get(f"http://127.0.0.1:{dbg_port}/json/list")
                    ).json()
                    page = next((p for p in pages if p["type"] == "page"), None)
                    if page:
                        ws_url = page["webSocketDebuggerUrl"]
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.05)
        assert ws_url
        async with websockets.connect(ws_url, max_size=20_000_000) as ws:
            cdp = _CdpClient(ws)
            await cdp.cmd("Page.enable")
            await cdp.cmd("Runtime.enable")
            await cdp.cmd("Network.enable")
            await cdp.cmd(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": 1440,
                    "height": 900,
                    "deviceScaleFactor": 1,
                    "mobile": False,
                },
            )
            base = f"http://127.0.0.1:{port}/"
            await cdp.cmd("Page.navigate", {"url": base})
            await cdp.wait_for("document.readyState === 'complete'")
            await cdp.eval(
                "fetch('/auth/login', {method: 'POST', "
                "headers: {'Content-Type': 'application/json'}, "
                "body: JSON.stringify({password: 'pw'})})"
                ".then((r) => r.json())"
            )
            await _reload_and_wait_app(cdp)
            await cdp.eval("document.getElementById('dashboardBtn').click()")
            await cdp.wait_for(
                "Boolean(document.querySelector("
                "'#dashboardBody .dash-kpi-grid'))"
            )
            overview = await cdp.eval(
                "(() => ({ tabs: [...document.querySelectorAll("
                "'#dashTabs .dash-tab')].map((b) => b.textContent.trim()),"
                " overflow: document.documentElement.scrollWidth"
                " > window.innerWidth,"
                " hasAction: Boolean(document.querySelector("
                "'.dash-action-card')) }))()"
            )
            assert overview["tabs"] == [
                "总览",
                "自动化",
                "用量与成本",
                "上下文压缩",
                "记忆",
            ]
            assert overview["hasAction"] is True
            assert overview["overflow"] is False

            await cdp.eval(
                "[...document.querySelectorAll('#dashTabs .dash-tab')]"
                ".find((b) => b.textContent.trim() === '用量与成本').click()"
            )
            await cdp.wait_for(
                "Boolean(document.querySelector("
                "'#dashboardBody .dash-stack-svg'))"
                " && Boolean(document.querySelector("
                "'#dashboardBody .dash-usage-row'))"
            )
            usage = await cdp.eval(
                "(async () => {"
                " document.querySelector("
                "'#dashboardBody .dash-usage-row').click();"
                " await new Promise((r) => setTimeout(r, 250));"
                " return {"
                "  waterfall: document.querySelectorAll('.dash-wf-row')"
                ".length,"
                "  unlinked: Boolean(document.querySelector("
                "'.dash-unlinked-note')),"
                "  overflow: document.documentElement.scrollWidth"
                " > window.innerWidth"
                " }; })()"
            )
            assert usage["waterfall"] >= 2, usage
            assert usage["unlinked"] is True
            assert usage["overflow"] is False

            await cdp.eval(
                "[...document.querySelectorAll('#dashTabs .dash-tab')]"
                ".find((b) => b.textContent.trim() === '记忆').click()"
            )
            await cdp.wait_for(
                "Boolean(document.querySelector("
                "'#dashboardBody .dash-mem-status-card'))"
            )
            mem_res = await cdp.eval(
                "(async () => {"
                " [...document.querySelectorAll('[data-mem-view]')]"
                "  .find((b) => b.dataset.memView === 'runs').click();"
                " await new Promise((r) => setTimeout(r, 150));"
                " [...document.querySelectorAll('#dashboardBody button')]"
                "  .find((b) => b.textContent.trim() === '查看 Diff')"
                "?.click();"
                " await new Promise((r) => setTimeout(r, 250));"
                " return {"
                "  adds: document.querySelectorAll("
                "'.dash-diff-pre .diff-add').length,"
                "  overflow: document.documentElement.scrollWidth"
                " > window.innerWidth"
                " }; })()"
            )
            assert mem_res["adds"] >= 1, mem_res
            assert mem_res["overflow"] is False

            await cdp.eval("document.getElementById('dashSearchBtn').click()")
            await cdp.wait_for(
                "!document.getElementById('paletteSearchTabs')"
                ".classList.contains('hidden')"
            )
            search_tabs = await cdp.eval(
                "[...document.querySelectorAll("
                "'#paletteSearchTabs .palette-search-tab')]"
                ".map((b) => b.textContent.trim())"
            )
            assert search_tabs == ["全部", "消息", "附件与产物", "审批", "报错"]
            await cdp.eval(
                "(() => { const o = document.getElementById("
                "'paletteOverlay'); o.dispatchEvent(new MouseEvent("
                "'mousedown', { bubbles: true })); })()"
            )

            for width in (375, 360):
                await cdp.cmd(
                    "Emulation.setDeviceMetricsOverride",
                    {
                        "width": width,
                        "height": 800,
                        "deviceScaleFactor": 2,
                        "mobile": True,
                    },
                )
                await _reload_and_wait_app(cdp)
                await cdp.eval(
                    "document.getElementById('mobileNavBtn').click()"
                )
                await cdp.eval(
                    "document.getElementById('mOpenDashboard').click()"
                )
                try:
                    await cdp.wait_for(
                        "Boolean(document.querySelector("
                        "'#mDashboardBody .dash-kpi-grid'))",
                        max_wait=15.0,
                    )
                except AssertionError as exc:
                    diag = await cdp.eval(
                        "({ page: document.getElementById('appView')"
                        ".dataset.mobilePage, body: document.getElementById("
                        "'mDashboardBody').innerHTML.slice(0, 200) })"
                    )
                    raise AssertionError(
                        f"mobile dashboard missing at width={width}: {diag}; "
                        f"exceptions={cdp.exceptions}; "
                        f"console={cdp.console_errors}"
                    ) from exc
                mob = await cdp.eval(
                    "(() => {"
                    " const charts = document.querySelector("
                    "'#mDashboardBody .dash-secondary-charts');"
                    " const btns = [...document.querySelectorAll("
                    "'#mDashboardBody .dash-seg-btn, #mdashTabs .dash-tab')];"
                    " return {"
                    "  overflow: document.documentElement.scrollWidth"
                    " > window.innerWidth,"
                    "  chartsHidden: !charts || getComputedStyle(charts)"
                    ".display === 'none',"
                    "  minTouch: btns.length ? Math.min(...btns.map((b) =>"
                    " b.getBoundingClientRect().height)) : 36"
                    " }; })()"
                )
                assert mob["overflow"] is False, (width, mob)
                assert mob["chartsHidden"] is True, (width, mob)
                assert mob["minTouch"] >= 36, (width, mob)
                for tab_name in ("用量与成本", "记忆", "自动化"):
                    await cdp.eval(
                        "[...document.querySelectorAll('#mdashTabs .dash-tab')]"
                        f".find((b) => b.textContent.trim() === '{tab_name}')"
                        ".click()"
                    )
                    await asyncio.sleep(0.2)
                    tab_overflow = await cdp.eval(
                        "document.documentElement.scrollWidth > "
                        "window.innerWidth"
                    )
                    assert tab_overflow is False, (width, tab_name)
            assert not cdp.exceptions, cdp.exceptions
    finally:
        if proc.poll() is None:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        await asyncio.to_thread(proc.wait, 5)
        server.should_exit = True
        await asyncio.wait_for(serve_task, timeout=5)
        await ledger.close()
