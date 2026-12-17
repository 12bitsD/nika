"""P2 Slice 1: monotonic ThreadStore watermarks, run latches & WAL snapshots."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest

from nika.contracts import (
    IngressEnvelope,
    ReplyKind,
    ReplyTarget,
)
from nika.im.feishu import FeishuAdapter
from nika.runtime.events import OutputEventBus
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from nika.web.http_sse import _global_activity_snapshot
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


class _NoopScheduler:
    pass


def _make_app(ledger: NikaLedger, bus: OutputEventBus) -> Any:
    return create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=_NoopScheduler(),  # type: ignore[arg-type]
                allowlist=frozenset({"ou_owner"}),
            ),
            auth=SingleUserAuth.from_plaintext("pw"),
            ledger=ledger,
            event_bus=bus,
        )
    )


async def _seed_ingress(
    ledger: NikaLedger, tk: str, eid: str, prompt: str = "hi"
) -> str:
    dec = await ledger.accept_ingress(
        IngressEnvelope(
            event_id=eid,
            source="web",
            thread_key=tk,
            prompt=prompt,
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    assert dec.task is not None
    return dec.task.task_id


async def _authed_client(
    app: Any,
) -> httpx.AsyncClient:
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )
    login = await client.post("/auth/login", json={"password": "pw"})
    client.cookies.set("nika_session", login.cookies["nika_session"])
    return client


def test_probe_a_refresh_preserves_inflight_sse_activity_and_title() -> None:
    out = _run_node(
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadStore }} from '{_STATIC}thread_store.js';\n"
        "const store = new ThreadStore();\n"
        "const existing = {\n"
        "  thread_key: 'web:a', title: 'old', custom_title: '',\n"
        "  updated_at: '2026-12-12T10:00:00Z', activity_state: 'idle',\n"
        "  running_count: 0, queued_count: 0, waiting_count: 0,\n"
        "  has_waiting: false, running_specs: [],\n"
        "};\n"
        "store.bindRows([existing]);\n"
        "const startStamp = store.stamp;\n"
        "store.applySseEvent('web:a', {\n"
        "  seq: 20, kind: 'state_sync', specialist: 'coder',\n"
        "  payload: { state: 'queue_updated', op: 'dispatch_board',\n"
        "    thread_activity: { running: 1, queued: 0, waiting: 0,\n"
        "      specs: ['coder'], active_task_id: 't1' } },\n"
        "});\n"
        "store.applySseEvent('web:a', {\n"
        "  seq: 21, kind: 'title_updated',\n"
        "  created_at: '2026-12-12T10:01:00Z',\n"
        "  payload: { title: 'Fresh title', custom_title: 'Fresh title' },\n"
        "});\n"
        "existing.title = 'Fresh title';\n"
        "existing.custom_title = 'Fresh title';\n"
        "existing.updated_at = '2026-12-12T10:01:00Z';\n"
        "// Stale full /api/threads response (older watermark, idle, old title).\n"
        "const stale = store.mergeThreads({\n"
        "  epoch: 'ep1', activity_seq: 18,\n"
        "  threads: [{ thread_key: 'web:a', title: 'old', custom_title: '',\n"
        "    updated_at: '2026-12-12T10:00:00Z', activity_state: 'idle',\n"
        "    running_count: 0, queued_count: 0, waiting_count: 0,\n"
        "    has_waiting: false, running_specs: [] }],\n"
        "}, { startStamp });\n"
        "const r1 = stale.threads[0];\n"
        "const snap1 = { state: r1.activity_state, run: r1.running_count, title: r1.title };\n"
        "// Same-watermark snapshot right after SSE (activitySub > 0) is ignored.\n"
        "const sameSeq = store.mergeThreads({\n"
        "  epoch: 'ep1', activity_seq: 20,\n"
        "  threads: [{ thread_key: 'web:a', title: 'old',\n"
        "    updated_at: '2026-12-12T10:00:00Z', activity_state: 'idle',\n"
        "    running_count: 0, queued_count: 0, waiting_count: 0 }],\n"
        "}, { startStamp: store.stamp });\n"
        "const sameState = sameSeq.threads[0].activity_state;\n"
        "// Strictly newer snapshot applies normally.\n"
        "const fresh = store.mergeThreads({\n"
        "  epoch: 'ep1', activity_seq: 25,\n"
        "  threads: [{ thread_key: 'web:a', title: 'Fresh title',\n"
        "    updated_at: '2026-12-12T10:02:00Z', activity_state: 'idle',\n"
        "    running_count: 0, queued_count: 0, waiting_count: 0,\n"
        "    has_waiting: false, running_specs: [] }],\n"
        "}, { startStamp: store.stamp });\n"
        "const r3 = fresh.threads[0];\n"
        "process.stdout.write(JSON.stringify({\n"
        "  staleState: snap1.state, staleRun: snap1.run,\n"
        "  staleTitle: snap1.title, sameState,\n"
        "  freshState: r3.activity_state, maxSeq: store.maxSeq,\n"
        "}));"
    )
    assert out == {
        "staleState": "running",
        "staleRun": 1,
        "staleTitle": "Fresh title",
        "sameState": "running",
        "freshState": "idle",
        "maxSeq": 25,
    }


def test_probe_a_navigator_refresh_routes_through_thread_store() -> None:
    out = _run_node(
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ threadStore }} from '{_STATIC}thread_store.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const model = new ThreadListModel();\n"
        "model.setThreads([{\n"
        "  thread_key: 'web:a', title: 't', updated_at: '2026-12-12T10:00:00Z',\n"
        "  activity_state: 'idle', running_count: 0, queued_count: 0,\n"
        "  waiting_count: 0, has_waiting: false, running_specs: [],\n"
        "}], '', [], {});\n"
        "let release;\n"
        "const gate = new Promise((r) => { release = r; });\n"
        "const nav = new ThreadNavigator('web:a', {\n"
        "  doc: fakeDoc, model,\n"
        "  api: async () => {\n"
        "    await gate;\n"
        "    return { ok: true, json: async () => ({\n"
        "      epoch: 'ep1', activity_seq: 10,\n"
        "      threads: [{ thread_key: 'web:a', title: 't',\n"
        "        updated_at: '2026-12-12T10:00:00Z', activity_state: 'idle',\n"
        "        running_count: 0, queued_count: 0, waiting_count: 0,\n"
        "        has_waiting: false, running_specs: [] }],\n"
        "      groups: [],\n"
        "    }) };\n"
        "  },\n"
        "  feed: { activeTasks: new Set(), turns: new Map(), approvalId: '' },\n"
        "  sidebar: { renderContainer() {} },\n"
        "  isMobile: () => false,\n"
        "});\n"
        "const pending = nav.refresh('');\n"
        "nav.applySseActivity('web:a', {\n"
        "  running: 1, queued: 0, waiting: 0, specs: ['coder'],\n"
        "  active_task_id: 't1',\n"
        "}, 15);\n"
        "release();\n"
        "await pending;\n"
        "const row = model.byKey.get('web:a');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  state: row.activity_state, running: row.running_count,\n"
        "}));"
    )
    assert out == {"state": "running", "running": 1}


def test_probe_e_slim_activity_watermark_and_absent_thread_guard() -> None:
    out = _run_node(
        f"import {{ ThreadStore }} from '{_STATIC}thread_store.js';\n"
        "const store = new ThreadStore();\n"
        "const [rowA, rowB] = store.mergeThreads({\n"
        "  epoch: 'ep1', activity_seq: 10,\n"
        "  threads: [{ thread_key: 'web:a', activity_state: 'idle' },\n"
        "    { thread_key: 'web:b', activity_state: 'running',\n"
        "      running_count: 1, queued_count: 0, waiting_count: 0 }],\n"
        "}).threads;\n"
        "const pollStart = store.stamp;\n"
        "// SSE marks web:a running at seq 20 while fields=activity is in flight.\n"
        "store.applySseActivity('web:a', {\n"
        "  running: 1, queued: 2, waiting: 0, specs: ['coder'],\n"
        "}, { seq: 20 });\n"
        "// 1) Stale response omits web:a entirely and reports web:b idle at S=10.\n"
        "const m1 = store.mergeSlimActivity(\n"
        "  { epoch: 'ep1', activity_seq: 10, activity: {} },\n"
        "  { startStamp: pollStart },\n"
        ");\n"
        "const afterStale = {\n"
        "  a: rowA.activity_state, ar: rowA.running_count, aq: rowA.queued_count,\n"
        "  b: rowB.activity_state, aSkipped: !m1.changed.has('web:a'),\n"
        "};\n"
        "// 2) Same-watermark response (S=20 == activitySeq, activitySub > 0).\n"
        "store.mergeSlimActivity(\n"
        "  { epoch: 'ep1', activity_seq: 20, activity: {} },\n"
        "  { startStamp: store.stamp },\n"
        ");\n"
        "const afterSame = rowA.activity_state;\n"
        "// 3) Fresh poll at S=26 clears both absent web:a and web:b to idle.\n"
        "const m3 = store.mergeSlimActivity(\n"
        "  { epoch: 'ep1', activity_seq: 26, activity: {} },\n"
        "  { startStamp: store.stamp },\n"
        ");\n"
        "process.stdout.write(JSON.stringify({\n"
        "  ...afterStale, afterSame, finalA: rowA.activity_state,\n"
        "  finalB: rowB.activity_state, cleared: m3.changed.has('web:a'),\n"
        "}));"
    )
    assert out == {
        "a": "running",
        "ar": 1,
        "aq": 2,
        "b": "idle",
        "aSkipped": True,
        "afterSame": "running",
        "finalA": "idle",
        "finalB": "idle",
        "cleared": True,
    }


def test_probe_b_load_earlier_historical_only_preserves_live_state() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ AgentBar }} from '{_STATIC}agent_bar.js';\n"
        "const approvals = [];\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  currentThread: () => 'web:hist',\n"
        "  onApproval: (a) => approvals.push(a ? a.id : ''),\n"
        "});\n"
        "const bar = new AgentBar(fakeDoc, fakeDoc.createElement('div'), {\n"
        "  onFocus() {},\n"
        "});\n"
        "bar.reset('web:hist');\n"
        "feed.applyHistory([{\n"
        "  task_id: 'live1', kind: 'ingress', specialist: 'main',\n"
        "  status: 'running', prompt: 'current run', first_seq: 50, last_seq: 55,\n"
        "}], [{ kind: 'task_started', task_id: 'live1', seq: 50,\n"
        "  specialist: 'main', payload: { status: 'running', prompt: 'current run' } }]);\n"
        "const liveView = feed.turns.get('live1');\n"
        "// Load an older page containing need_decision, blocked, running & sync.\n"
        "feed.applyHistory([\n"
        "  { task_id: 'old_nd', kind: 'ingress', specialist: 'main',\n"
        "    status: 'need_decision', prompt: 'old approval', first_seq: 10, last_seq: 12 },\n"
        "  { task_id: 'old_blk', kind: 'dispatch', specialist: 'coder',\n"
        "    status: 'blocked', prompt: 'old blocked', first_seq: 13, last_seq: 15 },\n"
        "  { task_id: 'old_run', kind: 'dispatch', specialist: 'eval',\n"
        "    status: 'running', prompt: 'old running', first_seq: 16, last_seq: 18 },\n"
        "  { task_id: 'live1', kind: 'ingress', specialist: 'main',\n"
        "    status: 'done', prompt: 'current run', first_seq: 50, last_seq: 60 },\n"
        "], [\n"
        "  { kind: 'task_started', task_id: 'old_nd', seq: 10, specialist: 'main',\n"
        "    payload: { status: 'running', prompt: 'old approval' } },\n"
        "  { kind: 'need_decision', task_id: 'old_nd', seq: 12, specialist: 'main',\n"
        "    payload: { approval_id: 'old_ap', text: 'old plan?' } },\n"
        "  { kind: 'state_sync', task_id: 'old_blk', seq: 15, specialist: 'coder',\n"
        "    payload: { state: 'blocked', specialist: 'coder' } },\n"
        "  { kind: 'state_sync', task_id: 'old_run', seq: 18, specialist: 'eval',\n"
        "    payload: { state: 'running', specialist: 'eval' } },\n"
        "  { kind: 'state_sync', seq: 19, payload: {\n"
        "    state: 'queue_updated', op: 'dispatch_board',\n"
        "    dispatch_tasks: [{ task_id: 'old_run', specialist: 'eval', status: 'running' }],\n"
        "  } },\n"
        "  { kind: 'final', task_id: 'live1', seq: 60, specialist: 'main',\n"
        "    payload: { text: 'stale final from overlap' } },\n"
        "], { preserveScroll: true, historicalOnly: true, hasMoreTurns: false });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  hasOldTurns: feed.turns.has('old_nd') && feed.turns.has('old_blk'),\n"
        "  active: [...feed.activeTasks],\n"
        "  waiting: [...feed.waitingTasks],\n"
        "  approvalId: feed.approvalId,\n"
        "  approvals,\n"
        "  liveTerminal: liveView.terminal,\n"
        "  livePhase: feed.taskProgress.get('live1')?.phase,\n"
        "  oldNdApproval: feed.turns.get('old_nd')?.approval || null,\n"
        "  oldRunPhase: feed.taskProgress.get('old_run')?.phase || '',\n"
        "  barAgents: bar.agents.size,\n"
        "}));"
    )
    assert out == {
        "hasOldTurns": True,
        "active": ["live1"],
        "waiting": [],
        "approvalId": "",
        "approvals": [""],
        "liveTerminal": False,
        "livePhase": "running",
        "oldNdApproval": None,
        "oldRunPhase": "",
        "barAgents": 0,
    }


def test_probe_c_agent_bar_latch_blocks_late_events_and_allows_resume() -> None:
    out = _run_node(
        f"import {{ AgentBar }} from '{_STATIC}agent_bar.js';\n"
        f"import {{ ThreadStore }} from '{_STATIC}thread_store.js';\n"
        "const store = new ThreadStore();\n"
        "const makeBar = (tk) => {\n"
        "  const b = new AgentBar(fakeDoc, fakeDoc.createElement('div'), { onFocus() {} });\n"
        "  b.reset(tk);\n"
        "  b.agents.set('coder', 'idle');\n"
        "  return b;\n"
        "};\n"
        "const start = { kind: 'task_started', task_id: 't1', seq: 5,\n"
        "  specialist: 'coder', payload: { status: 'running' } };\n"
        "const results = {};\n"
        "// Case 1: final(seq=10) then delayed task_started/step/text_delta/sync.\n"
        "{\n"
        "  const b = makeBar('web:f');\n"
        "  b.applyEvent(start);\n"
        "  b.applyEvent({ kind: 'final', task_id: 't1', seq: 10,\n"
        "    specialist: 'coder', payload: { text: 'done' } });\n"
        "  const settled = b.agents.get('coder');\n"
        "  b.applyEvent(start);\n"
        "  b.applyEvent({ kind: 'step', task_id: 't1', seq: 6, specialist: 'coder', payload: { step: 1 } });\n"
        "  b.applyEvent({ kind: 'text_delta', seq: 7, specialist: 'coder', payload: { delta: 'x' } });\n"
        "  b.applyEvent({ kind: 'state_sync', task_id: 't1', seq: 8, specialist: 'coder', payload: { state: 'running' } });\n"
        "  results.finalCase = [settled, b.agents.get('coder')];\n"
        "}\n"
        "// Case 2: thread-wide state_sync(stopped, seq=11) without task_id.\n"
        "{\n"
        "  const b = makeBar('web:s');\n"
        "  b.applyEvent(start);\n"
        "  b.applyEvent({ kind: 'state_sync', seq: 11, payload: { state: 'stopped' } });\n"
        "  const settled = b.agents.get('coder');\n"
        "  b.applyEvent(start);\n"
        "  b.applyEvent({ kind: 'state_sync', task_id: 't1', seq: 9, specialist: 'coder', payload: { state: 'running' } });\n"
        "  results.stopCase = [settled, b.agents.get('coder')];\n"
        "}\n"
        "// Case 3: dispatch_board(seq=20) marks t1 done, then delayed start(seq=5).\n"
        "{\n"
        "  const b = makeBar('web:b');\n"
        "  b.applyEvent(start);\n"
        "  b.applyEvent({ kind: 'state_sync', seq: 20, payload: {\n"
        "    state: 'queue_updated', op: 'dispatch_board',\n"
        "    agents: [{ specialist: 'coder', task_id: 't1', status: 'done' }],\n"
        "  } });\n"
        "  const settled = b.agents.get('coder');\n"
        "  b.applyEvent(start);\n"
        "  const afterLate = b.agents.get('coder');\n"
        "  b.applyEvent({ kind: 'state_sync', task_id: 't1', seq: 21,\n"
        "    specialist: 'coder', payload: { state: 'resumed' } });\n"
        "  results.boardCase = [settled, afterLate, b.agents.get('coder')];\n"
        "}\n"
        "process.stdout.write(JSON.stringify(results));"
    )
    assert out == {
        "finalCase": ["done", "done"],
        "stopCase": ["done", "done"],
        "boardCase": ["done", "done", "running"],
    }


def test_probe_d_history_race_with_optimistic_send_keeps_bubble() -> None:
    out = _run_node(
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ threadStore }} from '{_STATIC}thread_store.js';\n"
        f"import {{ createComposerHooks }} from '{_STATIC}wiring.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const feed = makeFeedView(FeedView, { currentThread: () => 'web:race' });\n"
        "let resets = 0;\n"
        "const origReset = feed.reset.bind(feed);\n"
        "feed.reset = () => { resets += 1; origReset(); };\n"
        "const nav = new ThreadNavigator('web:race', {\n"
        "  doc: fakeDoc, feed, session: { noteSeq() {} }, agentBar: null,\n"
        "  model: new ThreadListModel(), sidebar: {}, isMobile: () => false,\n"
        "});\n"
        "const handlers = nav.sessionHandlers();\n"
        "// User sends while /history is in flight (wiring.handleSent bumps localGen).\n"
        "const fakeApp = {\n"
        "  nav, feed, doc: fakeDoc,\n"
        "  composer: { specialist: 'main' },\n"
        "  agentBar: { focus: 'main', activeSessionId: () => '' },\n"
        "};\n"
        "createComposerHooks(fakeApp).onSent('optimistic question', false, 'opt1', {});\n"
        "handlers.onHistory({\n"
        "  epoch: 'ep1', activity_seq: 4, latest_seq: 4,\n"
        "  turns: [{ task_id: 'h1', kind: 'ingress', specialist: 'main',\n"
        "    status: 'done', prompt: 'older turn', first_seq: 1, last_seq: 4 }],\n"
        "  events: [{ kind: 'final', task_id: 'h1', seq: 4, payload: { text: 'old answer' } }],\n"
        "  thread_activity: { running: 0, queued: 0, waiting: 0, specs: [] },\n"
        "});\n"
        "const optView = feed.turns.get('opt1');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  resets,\n"
        "  hasOptimistic: Boolean(optView),\n"
        "  optimisticText: optView ? optView.userText || optView.root.textContent : '',\n"
        "  stillActive: feed.activeTasks.has('opt1'),\n"
        "  hasHistory: feed.turns.has('h1'),\n"
        "  historyTerminal: feed.turns.get('h1')?.terminal,\n"
        "}));"
    )
    assert out["resets"] == 0
    assert out["hasOptimistic"] is True
    assert "optimistic question" in out["optimisticText"]
    assert out["stillActive"] is True
    assert out["hasHistory"] is True


def test_blocked_terminal_latch_and_genuine_resume_compat() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView, { currentThread: () => 'web:blk' });\n"
        "feed.applyHistory([{\n"
        "  task_id: 'b1', kind: 'ingress', specialist: 'main', status: 'blocked',\n"
        "  prompt: 'job', updated_at: '2026-12-12T10:00:10Z',\n"
        "  first_seq: 1, last_seq: 10,\n"
        "}], []);\n"
        "// Late task_started with seq <= terminal seq: ignored.\n"
        "feed.applyEvent({ kind: 'task_started', task_id: 'b1', seq: 5,\n"
        "  created_at: '2026-12-12T10:00:01Z', payload: { status: 'running' } });\n"
        "const afterOldStart = feed.activeTasks.has('b1');\n"
        "// Late running sync without started_at and older created_at: ignored.\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'b1', seq: 11,\n"
        "  created_at: '2026-12-12T10:00:05Z', payload: { state: 'running' } });\n"
        "const afterOldSync = feed.activeTasks.has('b1');\n"
        "// Late step / text_delta from settled run: ignored.\n"
        "feed.applyEvent({ kind: 'text_delta', task_id: 'b1', seq: 8,\n"
        "  payload: { step: 1, delta: 'stale' } });\n"
        "const afterOldDelta = feed.turns.get('b1').composeText();\n"
        "// Genuine same-task resume via state_sync(resumed).\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'b1', seq: 12,\n"
        "  created_at: '2026-12-12T10:01:00Z', payload: { state: 'resumed' } });\n"
        "feed.applyEvent({ kind: 'text_delta', task_id: 'b1', seq: 13,\n"
        "  payload: { step: 2, delta: 'fresh output' } });\n"
        "const v = feed.turns.get('b1');\n"
        "const resumedActive = feed.activeTasks.has('b1');\n"
        "const resumedText = v.composeText();\n"
        "// Block again, then reopen via strictly newer started_at.\n"
        "feed.applyEvent({ kind: 'final', task_id: 'b1', seq: 14,\n"
        "  created_at: '2026-12-12T10:02:00Z',\n"
        "  payload: { text: 'wait', alert_reason: 'blocked' } });\n"
        "const blockedAgain = v.isBlocked && !feed.activeTasks.has('b1');\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'b1', seq: 15,\n"
        "  created_at: '2026-12-12T10:03:00Z',\n"
        "  payload: { state: 'running', started_at: '2026-12-12T10:03:00Z' } });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  afterOldStart, afterOldSync, afterOldDelta,\n"
        "  resumedActive, resumedText,\n"
        "  blockedAgain,\n"
        "  reopenedByStartedAt: !v.terminal && !v.isBlocked && feed.activeTasks.has('b1'),\n"
        "}));"
    )
    assert out == {
        "afterOldStart": False,
        "afterOldSync": False,
        "afterOldDelta": "",
        "resumedActive": True,
        "resumedText": "fresh output",
        "blockedAgain": True,
        "reopenedByStartedAt": True,
    }


def test_epoch_rebaseline_and_multi_tab_global_sync() -> None:
    out = _run_node(
        f"import {{ ThreadStore }} from '{_STATIC}thread_store.js';\n"
        f"import {{ NotificationController }} from '{_STATIC}notifications.js';\n"
        "const store = new ThreadStore();\n"
        "store.mergeThreads({ epoch: 'ep1', activity_seq: 100, threads: [\n"
        "  { thread_key: 'web:x', activity_state: 'running', running_count: 1 },\n"
        "] });\n"
        "store.latchRun('web:x', 't_old', { status: 'done', seq: 100 });\n"
        "// New daemon epoch with smaller seq must re-baseline cleanly.\n"
        "const res = store.mergeThreads({ epoch: 'ep2', activity_seq: 3, threads: [\n"
        "  { thread_key: 'web:x', activity_state: 'idle', running_count: 0,\n"
        "    queued_count: 0, waiting_count: 0 },\n"
        "] });\n"
        "const ctrl = new NotificationController({\n"
        "  doc: fakeDoc, win: {},\n"
        "  getCurrentThread: () => 'web:cur',\n"
        "  onOpenThread() {},\n"
        "  onGlobalSnapshot: (s) => store.applyGlobalSnapshot(s),\n"
        "  onGlobalEvent: (ev) => store.applySseEvent(ev.thread_key, ev),\n"
        "});\n"
        "ctrl.lockRole = 'LEADER';\n"
        "ctrl.applySnapshot({ epoch: 'ep2', cursor: 7, tasks: [\n"
        "  { thread_key: 'web:bg', task_id: 'tb', specialist: 'coder', status: 'running' },\n"
        "] });\n"
        "ctrl.ingest({ seq: 9, thread_key: 'web:bg', task_id: 'tb', kind: 'final',\n"
        "  specialist: 'coder', payload: { text: 'done' } }, true);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  epochChanged: res.epochChanged, epoch: store.epoch, maxSeq: store.maxSeq,\n"
        "  oldLatchCleared: store.runLatch('web:x', 't_old') === null,\n"
        "  bgLatch: store.runLatch('web:bg', 'tb')?.status,\n"
        "  bgLatchSeq: store.runLatch('web:bg', 'tb')?.seq,\n"
        "}));"
    )
    assert out == {
        "epochChanged": True,
        "epoch": "ep2",
        "maxSeq": 9,
        "oldLatchCleared": True,
        "bgLatch": "done",
        "bgLatchSeq": 9,
    }


async def test_backend_wal_snapshot_pins_watermark_before_business_reads(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "wal_snap.db"
    ledger = NikaLedger(db_path)
    bus = OutputEventBus(ledger)
    try:
        tid = await _seed_ingress(ledger, "web:w", "ev1", "question")
        await ledger.mark_task_running(tid)
        await bus.emit(
            thread_key="web:w",
            task_id=tid,
            session_id="s1",
            specialist="main",
            kind="task_started",
            payload={"kind": "ingress", "prompt": "question"},
        )
        app = _make_app(ledger, bus)
        client = await _authed_client(app)
        try:
            r_threads = (await client.get("/api/threads")).json()
            r_act = (
                await client.get("/api/threads?fields=activity")
            ).json()
            r_hist = (await client.get("/api/threads/web:w/history?include_panels=1")).json()
            expected_seq = await ledger.max_global_output_seq()
            assert expected_seq > 0
            for payload in (r_threads, r_act, r_hist):
                assert payload["activity_seq"] == expected_seq
            for payload in (r_threads, r_act):
                assert payload["epoch"] == ledger.get_db_epoch()
            assert r_hist["db_epoch"] == ledger.get_db_epoch()
            th_w = await ledger.get_thread("web:w")
            assert th_w is not None and r_hist["thread_epoch"] == th_w.epoch and r_hist["epoch"] == ledger.get_db_epoch()
            assert r_threads["threads"][0]["activity_state"] == "running"
            assert r_act["activity"]["web:w"]["running_count"] == 1
            assert r_hist["thread_activity"]["running"] == 1
            assert r_hist["latest_seq"] == expected_seq

            # Interleave a writer mid-snapshot: sidebar rows query writes a
            # brand-new event on a separate connection while the read snapshot
            # is open. The pinned activity_seq must NOT leap past the rows.
            orig_open = ledger._read_open_activity_sync
            wrote = {"done": False}

            def _concurrent_write() -> None:
                writer = sqlite3.connect(db_path)
                try:
                    writer.execute(
                        "INSERT INTO output_events("
                        "thread_key, task_id, session_id, specialist, kind,"
                        " payload_json, created_at) "
                        "VALUES ('web:other', 't_other', 's', 'main',"
                        " 'final', '{}', '2026-12-12T12:00:00Z')"
                    )
                    writer.commit()
                finally:
                    writer.close()

            def _spy_open(conn: sqlite3.Connection) -> Any:
                if not wrote["done"]:
                    wrote["done"] = True
                    # Run raw writer synchronously on a separate connection;
                    # WAL allows one writer alongside an open read snapshot.
                    _concurrent_write()
                return orig_open(conn)

            ledger._read_open_activity_sync = (  # type: ignore[method-assign]
                _spy_open
            )
            snap_seq, rows, _, open_act, _, _ = (
                await ledger.list_threads_snapshot()
            )
            assert wrote["done"] is True
            assert snap_seq == expected_seq
            assert "web:other" not in {r.thread_key for r in rows}
            assert "web:other" not in open_act
            assert await ledger.max_global_output_seq() == expected_seq + 1

            snap = await _global_activity_snapshot(ledger, expected_seq + 1)
            assert snap["epoch"] == ledger.get_db_epoch()
        finally:
            await client.aclose()
    finally:
        await ledger.close()


async def test_backend_memory_and_in_transaction_snapshot_no_nested_begin(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(":memory:")
    bus = OutputEventBus(ledger)
    try:
        assert ledger._read_conns == []
        tid = await _seed_ingress(ledger, "web:m", "m1", "memory run")
        await ledger.mark_task_running(tid)
        await bus.emit(
            thread_key="web:m",
            task_id=tid,
            session_id="s1",
            specialist="main",
            kind="task_started",
            payload={"kind": "ingress", "prompt": "memory run"},
        )
        # Already inside a write transaction: must reuse it, never BEGIN again.
        def _in_tx(conn: sqlite3.Connection) -> tuple[int, int]:
            assert conn.in_transaction
            seq, (open_act, _) = ledger._pin_snapshot(
                conn, lambda c, _s: ledger._read_open_activity_sync(c)
            )
            return seq, open_act["web:m"].running

        seq_in_tx, running_in_tx = await ledger._run_write(_in_tx)
        assert seq_in_tx > 0 and running_in_tx == 1

        app = _make_app(ledger, bus)
        client = await _authed_client(app)
        try:
            full = (await client.get("/api/threads")).json()
            slim = (
                await client.get("/api/threads?fields=activity")
            ).json()
            hist = (await client.get("/api/threads/web:m/history?include_panels=1")).json()
            assert full["activity_seq"] == seq_in_tx
            assert slim["activity_seq"] == seq_in_tx
            assert hist["activity_seq"] == seq_in_tx
            assert hist["thread_activity"]["running"] == 1
            assert full["epoch"] == ledger.get_db_epoch()
            assert hist["db_epoch"] == ledger.get_db_epoch()
        finally:
            await client.aclose()

        reopened = NikaLedger(tmp_path / "epoch.db")
        try:
            assert reopened.get_db_epoch()
            assert ":" in reopened.get_db_epoch()
        finally:
            await reopened.close()
    finally:
        await ledger.close()



def test_probe_a_exact_final_title_race_and_missing_thread_guard() -> None:
    out = _run_node(
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ threadStore }} from '{_STATIC}thread_store.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const model = new ThreadListModel();\n"
        "model.setThreads([\n"
        "  { thread_key: 'web:a', title: 'Old DB title', custom_title: '',\n"
        "    updated_at: '2026-12-12T10:00:00Z', activity_state: 'running',\n"
        "    running_count: 1, queued_count: 0, waiting_count: 0,\n"
        "    has_waiting: false, running_specs: ['coder'] },\n"
        "  { thread_key: 'web:new', title: 'Brand new', custom_title: '',\n"
        "    updated_at: '2026-12-12T10:02:00Z', activity_state: 'running',\n"
        "    running_count: 1, queued_count: 0, waiting_count: 0,\n"
        "    has_waiting: false, running_specs: ['main'] },\n"
        "], '', [], {});\n"
        "threadStore.reset();\n"
        "let release;\n"
        "const gate = new Promise((r) => { release = r; });\n"
        "const nav = new ThreadNavigator('web:a', {\n"
        "  doc: fakeDoc, model,\n"
        "  api: async () => {\n"
        "    await gate;\n"
        "    return { ok: true, json: async () => ({\n"
        "      epoch: 'ep1', activity_seq: 49,\n"
        "      threads: [{ thread_key: 'web:a', title: 'Old DB title',\n"
        "        custom_title: '', updated_at: '2026-12-12T10:00:00Z',\n"
        "        activity_state: 'running', running_count: 1,\n"
        "        queued_count: 0, waiting_count: 0, has_waiting: false,\n"
        "        running_specs: ['coder'] }],\n"
        "      groups: [],\n"
        "    }) };\n"
        "  },\n"
        "  sidebar: { renderContainer() {}, updateThreadTitle() {} },\n"
        "  feed: { activeTasks: new Set(), turns: new Map(), approvalId: '', applyEvent() {} },\n"
        "  isMobile: () => false,\n"
        "});\n"
        "const pending = nav.refresh('');\n"
        "const h = nav.sessionHandlers();\n"
        "h.onEvent({ kind: 'title_updated', thread_key: 'web:a', seq: 50,\n"
        "  created_at: '2026-12-12T10:01:00Z',\n"
        "  payload: { title: 'New SSE title', custom_title: 'New SSE title' } });\n"
        "h.onEvent({ kind: 'final', thread_key: 'web:a', task_id: 't1', seq: 51,\n"
        "  specialist: 'coder', payload: { text: 'done' } });\n"
        "nav.applySseActivity('web:a', {\n"
        "  running: 0, queued: 0, waiting: 0, specs: [], active_task_id: '',\n"
        "}, 51);\n"
        "threadStore.noteLifecycle('web:new', 52);\n"
        "release();\n"
        "await pending;\n"
        "const row = model.byKey.get('web:a');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  state: row.activity_state, title: row.title,\n"
        "  runningCount: row.running_count,\n"
        "  keptNew: model.byKey.has('web:new'),\n"
        "}));"
    )
    assert out == {
        "state": "idle",
        "title": "New SSE title",
        "runningCount": 0,
        "keptNew": True,
    }


def test_probe_b_load_earlier_after_live_final_keeps_terminal() -> None:
    out = _run_node(
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const feed = makeFeedView(FeedView, { currentThread: () => 'web:p' });\n"
        "feed.applyHistory([{\n"
        "  task_id: 'task_live', kind: 'ingress', specialist: 'main',\n"
        "  status: 'running', prompt: 'live', first_seq: 40, last_seq: 45,\n"
        "}], [{ kind: 'task_started', task_id: 'task_live', seq: 40,\n"
        "  payload: { status: 'running', prompt: 'live' } }], { hasMoreTurns: true });\n"
        "feed.applyEvent({ kind: 'final', task_id: 'task_live', seq: 46,\n"
        "  payload: { text: 'finished' } });\n"
        "const nav = new ThreadNavigator('web:p', {\n"
        "  doc: fakeDoc, feed, model: new ThreadListModel(), sidebar: null,\n"
        "  api: async () => ({ ok: true, json: async () => ({\n"
        "    epoch: 'ep1', activity_seq: 46, latest_seq: 46, has_more_turns: false,\n"
        "    turns: [\n"
        "      { task_id: 'task_old_q', kind: 'ingress', specialist: 'main',\n"
        "        status: 'need_decision', prompt: 'old q', first_seq: 10, last_seq: 12 },\n"
        "      { task_id: 'task_old_blocked', kind: 'dispatch', specialist: 'coder',\n"
        "        status: 'blocked', prompt: 'old b', first_seq: 13, last_seq: 15 },\n"
        "    ],\n"
        "    events: [\n"
        "      { kind: 'need_decision', task_id: 'task_old_q', seq: 12,\n"
        "        specialist: 'main', payload: { approval_id: 'ap_old_99', text: 'approve?' } },\n"
        "      { kind: 'final', task_id: 'task_old_blocked', seq: 15,\n"
        "        specialist: 'coder', payload: { text: 'stuck', alert_reason: 'blocked' } },\n"
        "    ],\n"
        "  }) }),\n"
        "  isMobile: () => false,\n"
        "});\n"
        "await nav.loadEarlier('task_live');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  active: [...feed.activeTasks], waiting: [...feed.waitingTasks],\n"
        "  approvalId: feed.approvalId,\n"
        "  liveTerminal: feed.turns.get('task_live').terminal,\n"
        "  livePhase: feed.taskProgress.get('task_live')?.phase,\n"
        "  hasOld: feed.turns.has('task_old_q') && feed.turns.has('task_old_blocked'),\n"
        "}));"
    )
    assert out == {
        "active": [],
        "waiting": [],
        "approvalId": "",
        "liveTerminal": True,
        "livePhase": "terminal",
        "hasOld": True,
    }


def test_probe_c_four_terminal_states_reject_stale_allow_resume() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ AgentBar }} from '{_STATIC}agent_bar.js';\n"
        f"import {{ ThreadStore }} from '{_STATIC}thread_store.js';\n"
        "const cases = [\n"
        "  ['done', { kind: 'final', payload: { text: 'ok' } }],\n"
        "  ['failed', { kind: 'error', payload: { text: 'boom' } }],\n"
        "  ['interrupted', { kind: 'state_sync', payload: { state: 'interrupted' } }],\n"
        "  ['blocked', { kind: 'final', payload: { text: 'wait', alert_reason: 'blocked' } }],\n"
        "];\n"
        "const results = {};\n"
        "for (const [name, termEv] of cases) {\n"
        "  const tk = 'web:' + name;\n"
        "  const feed = makeFeedView(FeedView, { currentThread: () => tk });\n"
        "  const bar = new AgentBar(fakeDoc, fakeDoc.createElement('div'), { onFocus() {} });\n"
        "  bar.reset(tk);\n"
        "  bar.agents.set('coder', 'idle');\n"
        "  const start = { kind: 'task_started', task_id: 't1', seq: 5, specialist: 'coder',\n"
        "    created_at: '2026-12-12T10:00:00Z',\n"
        "    payload: { status: 'running', prompt: 'job', started_at: '2026-12-12T10:00:00Z' } };\n"
        "  feed.applyEvent(start);\n"
        "  bar.applyEvent(start);\n"
        "  const fin = { ...termEv, task_id: 't1', seq: 10, specialist: 'coder',\n"
        "    created_at: '2026-12-12T10:00:05Z' };\n"
        "  feed.applyEvent(fin);\n"
        "  bar.applyEvent(fin);\n"
        "  const settledBar = bar.agents.get('coder');\n"
        "  for (const late of [\n"
        "    start,\n"
        "    { kind: 'step', task_id: 't1', seq: 6, specialist: 'coder',\n"
        "      created_at: '2026-12-12T10:00:01Z', payload: { step: 1 } },\n"
        "    { kind: 'text_delta', task_id: 't1', seq: 7, specialist: 'coder',\n"
        "      created_at: '2026-12-12T10:00:02Z', payload: { step: 1, delta: 'old' } },\n"
        "    { kind: 'state_sync', task_id: 't1', seq: 8, specialist: 'coder',\n"
        "      created_at: '2026-12-12T10:00:03Z', payload: { state: 'running' } },\n"
        "  ]) {\n"
        "    feed.applyEvent(late);\n"
        "    bar.applyEvent(late);\n"
        "  }\n"
        "  const blockedLate = { active: feed.activeTasks.size, bar: bar.agents.get('coder') };\n"
        "  const resume = name === 'blocked'\n"
        "    ? { kind: 'state_sync', task_id: 't1', seq: 11, specialist: 'coder',\n"
        "        created_at: '2026-12-12T10:00:08Z', payload: { state: 'resumed' } }\n"
        "    : { kind: 'state_sync', task_id: 't1', seq: 12, specialist: 'coder',\n"
        "        created_at: '2026-12-12T10:00:09Z',\n"
        "        payload: { state: 'running', started_at: '2026-12-12T10:00:09Z' } };\n"
        "  feed.applyEvent(resume);\n"
        "  bar.applyEvent(resume);\n"
        "  results[name] = {\n"
        "    settledBar, ...blockedLate,\n"
        "    reopenedFeed: feed.activeTasks.has('t1'),\n"
        "    reopenedBar: bar.agents.get('coder'),\n"
        "  };\n"
        "}\n"
        "process.stdout.write(JSON.stringify(results));"
    )
    assert out["done"]["settledBar"] == "done"
    assert out["failed"]["settledBar"] == "failed"
    assert out["interrupted"]["settledBar"] == "interrupted"
    assert out["blocked"]["settledBar"] == "blocked"
    for name in ("done", "failed", "interrupted", "blocked"):
        assert out[name]["active"] == 0
        assert out[name]["bar"] == out[name]["settledBar"]
        assert out[name]["reopenedFeed"] is True
        assert out[name]["reopenedBar"] == "running"


def test_run_latch_lru_cap_and_broadcast_follower_sync() -> None:
    out = _run_node(
        f"import {{ ThreadStore }} from '{_STATIC}thread_store.js';\n"
        f"import {{ NotificationController }} from '{_STATIC}notifications.js';\n"
        "const store = new ThreadStore();\n"
        "for (let i = 1; i <= 80; i++) {\n"
        "  store.latchRun('web:lru', 't' + i, { status: 'done', seq: i });\n"
        "}\n"
        "const follower = new NotificationController({\n"
        "  doc: fakeDoc, win: {},\n"
        "  getCurrentThread: () => '', onOpenThread() {},\n"
        "  onGlobalSnapshot: (s) => store.applyGlobalSnapshot(s),\n"
        "  onGlobalEvent: (ev) => store.applySseEvent(ev.thread_key, ev),\n"
        "});\n"
        "follower.lockRole = 'FOLLOWER';\n"
        "follower.handleBroadcast({\n"
        "  type: 'snapshot', epoch: 'epF', cursor: 120,\n"
        "  tasks: [{ thread_key: 'web:remote', task_id: 'tr', specialist: 'eval', status: 'running' }],\n"
        "});\n"
        "follower.handleBroadcast({\n"
        "  type: 'event', seq: 121, thread_key: 'web:remote', task_id: 'tr',\n"
        "  kind: 'final', specialist: 'eval', alert_reason: 'blocked',\n"
        "});\n"
        "process.stdout.write(JSON.stringify({\n"
        "  lruSize: store.runs.get('web:lru').size,\n"
        "  oldestEvicted: store.runLatch('web:lru', 't1') === null,\n"
        "  newestKept: store.runLatch('web:lru', 't80')?.seq,\n"
        "  epoch: store.epoch,\n"
        "  followerLatch: store.runLatch('web:remote', 'tr')?.status,\n"
        "}));"
    )
    assert out == {
        "lruSize": 64,
        "oldestEvicted": True,
        "newestKept": 80,
        "epoch": "epF",
        "followerLatch": "blocked",
    }


async def test_history_snapshot_consistent_under_concurrent_commit(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "hist_snap.db")
    bus = OutputEventBus(ledger)
    try:
        tid = await _seed_ingress(ledger, "web:h", "h1", "first")
        await ledger.mark_task_running(tid)
        await bus.emit(
            thread_key="web:h",
            task_id=tid,
            session_id="s1",
            specialist="main",
            kind="task_started",
            payload={"kind": "ingress", "prompt": "first"},
        )
        app = _make_app(ledger, bus)
        client = await _authed_client(app)
        try:
            from nika.storage import turn_projection_store as tps

            spied_tps: Any = tps
            orig_read = spied_tps.read_task_projection_sync
            fired = {"hit": False}

            def _spy_events(conn: sqlite3.Connection, task: Any, *, after_seq: int = 0) -> Any:
                if not fired["hit"]:
                    fired["hit"] = True
                    # Settle the running task + append final on another conn
                    # after MAX(seq) already pinned this read snapshot.
                    other = sqlite3.connect(ledger.path)
                    try:
                        other.execute(
                            "UPDATE tasks SET status = 'done' "
                            "WHERE task_id = ?",
                            (tid,),
                        )
                        other.execute(
                            "INSERT INTO output_events("
                            "thread_key, task_id, session_id, specialist,"
                            " kind, payload_json, created_at) "
                            "VALUES (?, ?, 's1', 'main', 'final', "
                            "'{\"text\":\"late\"}', '2026-12-12T12:00:00Z')",
                            (task.thread_key, tid),
                        )
                        other.commit()
                    finally:
                        other.close()
                return orig_read(conn, task, after_seq=after_seq)

            spied_tps.read_task_projection_sync = _spy_events
            try:
                body = (
                    await client.get("/api/threads/web:h/history?include_panels=1")
                ).json()
                assert fired["hit"] is True
                assert body["thread_activity"]["running"] == 1
                assert all(e["kind"] != "final" for e in body["events"])
                nxt = (
                    await client.get("/api/threads/web:h/history?include_panels=1")
                ).json()
                assert nxt["latest_seq"] == body["latest_seq"] + 1
                assert nxt["thread_activity"]["running"] == 0
                assert any(e["kind"] == "final" for e in nxt["events"])
            finally:
                spied_tps.read_task_projection_sync = orig_read
        finally:
            await client.aclose()
    finally:
        await ledger.close()


async def test_projection_materialization_reads_writer_conn_under_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The terminal-projection read must hold the ledger writer lock.

    It reads through `_conn`, the same sqlite3 connection `_write_tx` drives
    from another worker thread; two threads on one connection makes the
    second `BEGIN IMMEDIATE` fail instantly with SQLITE_BUSY ("database is
    locked") without ever consulting busy_timeout.
    """
    from nika.storage import turn_projection_store as tps

    ledger = NikaLedger(tmp_path / "proj_lock.db")
    seen: list[tuple[bool, bool]] = []

    def _spy(conn: Any, pairs: Any) -> Any:
        seen.append((ledger._lock.locked(), conn is ledger._conn))
        return tps.compute_terminal_projections_sync(conn, pairs)

    monkeypatch.setattr(
        "nika.storage.db.compute_terminal_projections_sync", _spy
    )
    try:
        tid = await _seed_ingress(ledger, "web:pl", "pl1", "first")
        await ledger.mark_task_running(tid)
        await ledger.settle_delivered(tid, "fm_pl", "done")
        # One writer call on its own is enough: `_work` materializes the dirty
        # terminal rows right after `fn()` returns, on this worker thread.
        await ledger._run_write(
            lambda conn: conn.execute("SELECT 1").fetchone()
        )
        assert seen, "projection materialization never ran"
        assert all(locked for locked, _ in seen), seen
        assert all(is_writer for _, is_writer in seen), seen
    finally:
        await ledger.close()


def test_r1_new_task_id_never_inherits_specialist_latch() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ AgentBar }} from '{_STATIC}agent_bar.js';\n"
        "const feed = makeFeedView(FeedView, { currentThread: () => 'web:n' });\n"
        "const bar = new AgentBar(fakeDoc, fakeDoc.createElement('div'), { onFocus() {} });\n"
        "bar.reset('web:n');\n"
        "const mkStart = (id, spec, seq) => ({\n"
        "  kind: 'task_started', task_id: id, specialist: spec, seq,\n"
        "  payload: { kind: 'dispatch', sender: 'agent',\n"
        "    sender_specialist: 'main', status: 'running',\n"
        "    dispatch: { goal: 'g-' + id, files: [], mode: 'sync' } },\n"
        "});\n"
        "const s1 = mkStart('d_err', 'coder', 1);\n"
        "const e1 = { kind: 'error', task_id: 'd_err', specialist: 'coder',\n"
        "  seq: 2, payload: { text: 'boom' } };\n"
        "feed.applyEvent(s1); bar.applyEvent(s1);\n"
        "feed.applyEvent(e1); bar.applyEvent(e1);\n"
        "const failedBar = bar.agents.get('coder');\n"
        "// New task_id reusing an older seq on same specialist must render & run.\n"
        "const s2 = mkStart('d_nd', 'coder', 1);\n"
        "feed.applyEvent(s2); bar.applyEvent(s2);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  failedBar,\n"
        "  hasCard: Boolean(feed.turns.get('d_nd')?.dispatchCard),\n"
        "  cardStatus:\n"
        "    feed.turns.get('d_nd')?.dispatchCard?.statusEl?.textContent,\n"
        "  active: feed.activeTasks.has('d_nd'),\n"
        "  barNow: bar.agents.get('coder'),\n"
        "}));"
    )
    assert out["failedBar"] == "failed"
    assert out["hasCard"] is True
    assert out["cardStatus"]
    assert out["active"] is True
    assert out["barNow"] == "running"


def test_r1_other_thread_global_sse_does_not_suppress_card_approval() -> None:
    out = _run_node(
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ threadStore }} from '{_STATIC}thread_store.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const approvals = [];\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  currentThread: () => 'web:a',\n"
        "  onApproval: (a) => approvals.push(a?.id || ''),\n"
        "});\n"
        "const nav = new ThreadNavigator('web:a', {\n"
        "  doc: fakeDoc, feed, session: { noteSeq() {} }, agentBar: null,\n"
        "  model: new ThreadListModel(), sidebar: { renderContainer() {} },\n"
        "  isMobile: () => false,\n"
        "});\n"
        "const handlers = nav.sessionHandlers();\n"
        "// Unrelated thread emits global SSE seq=105 while web:a history loads.\n"
        "threadStore.applySseEvent('web:other', {\n"
        "  seq: 105, kind: 'final', task_id: 't_other', specialist: 'main',\n"
        "  payload: { text: 'other done' },\n"
        "});\n"
        "handlers.onHistory({\n"
        "  epoch: 'ep1', activity_seq: 100, latest_seq: 100,\n"
        "  turns: [\n"
        "    { task_id: 't_wait', kind: 'ingress', specialist: 'main',\n"
        "      status: 'need_decision', prompt: 'need ok?', first_seq: 90, last_seq: 95 },\n"
        "    { task_id: 't_run', kind: 'dispatch', specialist: 'coder',\n"
        "      status: 'running', prompt: 'worker', first_seq: 96, last_seq: 100 },\n"
        "  ],\n"
        "  events: [\n"
        "    { kind: 'need_decision', task_id: 't_wait', seq: 95, specialist: 'main',\n"
        "      payload: { approval_id: 'ap_live_1', text: 'approve plan?' } },\n"
        "  ],\n"
        "  thread_activity: { running: 1, queued: 0, waiting: 1, specs: ['coder'] },\n"
        "});\n"
        "process.stdout.write(JSON.stringify({\n"
        "  globalMax: threadStore.maxSeq,\n"
        "  approvalBarId: feed.approvalId,\n"
        "  waiting: [...feed.waitingTasks],\n"
        "  active: [...feed.activeTasks],\n"
        "}));"
    )
    assert out == {
        "globalMax": 105,
        "approvalBarId": "ap_live_1",
        "waiting": ["t_wait"],
        "active": ["t_run"],
    }


def test_r1_epoch_aba_retired_poll_response_is_dropped() -> None:
    out = _run_node(
        f"import {{ ThreadStore }} from '{_STATIC}thread_store.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const store = new ThreadStore();\n"
        "store.mergeThreads({ epoch: 'ep1', activity_seq: 10, threads: [\n"
        "  { thread_key: 'web:t1', activity_state: 'idle', running_count: 0 },\n"
        "] });\n"
        "const pollStamp = store.stamp;\n"
        "// Daemon restarts: global SSE announces ep2 and a running task at seq=4.\n"
        "const [row] = store.mergeThreads({ epoch: 'ep2', activity_seq: 4, threads: [\n"
        "  { thread_key: 'web:t1', activity_state: 'running', running_count: 1 },\n"
        "] }).threads;\n"
        "// Old ep1 poll launched before restart arrives late.\n"
        "const oldSlim = store.mergeSlimActivity(\n"
        "  { epoch: 'ep1', activity_seq: 999, activity: {} },\n"
        "  { startStamp: pollStamp },\n"
        ");\n"
        "const oldFull = store.mergeThreads(\n"
        "  { epoch: 'ep1', activity_seq: 999, threads: [] },\n"
        "  { startStamp: pollStamp },\n"
        ");\n"
        "// Also verify ThreadNavigator.refreshActivity ignores retired epochs.\n"
        "const nav = new ThreadNavigator('web:t1', {\n"
        "  doc: fakeDoc,\n"
        "  model: new ThreadListModel(),\n"
        "  api: async () => ({ ok: true, json: async () => ({\n"
        "    epoch: 'ep1', activity_seq: 999, activity: {},\n"
        "  }) }),\n"
        "  feed: { activeTasks: new Set(), turns: new Map() },\n"
        "  isMobile: () => false,\n"
        "});\n"
        "await nav.refreshActivity();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  slimDropped: oldSlim.dropped, fullDropped: oldFull.dropped,\n"
        "  epoch: store.epoch, rowState: row.activity_state, maxSeq: store.maxSeq,\n"
        "}));"
    )
    assert out == {
        "slimDropped": True,
        "fullDropped": True,
        "epoch": "ep2",
        "rowState": "running",
        "maxSeq": 4,
    }


def test_r1_same_seq_late_sse_does_not_override_http_snapshot() -> None:
    out = _run_node(
        f"import {{ ThreadStore }} from '{_STATIC}thread_store.js';\n"
        "const store = new ThreadStore();\n"
        "const [row] = store.mergeSlimActivity({\n"
        "  epoch: 'ep1', activity_seq: 99,\n"
        "  activity: { 'web:s': { activity_state: 'running', running_count: 1 } },\n"
        "}).changed && store.mergeThreads({\n"
        "  epoch: 'ep1', activity_seq: 99,\n"
        "  threads: [{ thread_key: 'web:s', activity_state: 'running', running_count: 1 }],\n"
        "}).threads;\n"
        "store.mergeSlimActivity(\n"
        "  { epoch: 'ep1', activity_seq: 100, activity: {} },\n"
        "  { rows: [row] },\n"
        ");\n"
        "const afterHttp = row.activity_state;\n"
        "const accepted = store.applySseActivity('web:s', {\n"
        "  running: 1, queued: 0, waiting: 0, specs: ['coder'],\n"
        "}, { seq: 100, row });\n"
        "const afterSameSeqSse = row.activity_state;\n"
        "const acceptedNewer = store.applySseActivity('web:s', {\n"
        "  running: 1, queued: 0, waiting: 0, specs: ['coder'],\n"
        "}, { seq: 101, row });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  afterHttp, accepted, afterSameSeqSse,\n"
        "  acceptedNewer, afterNewer: row.activity_state,\n"
        "}));"
    )
    assert out == {
        "afterHttp": "idle",
        "accepted": False,
        "afterSameSeqSse": "idle",
        "acceptedNewer": True,
        "afterNewer": "running",
    }


async def test_r1_history_agents_share_pinned_snapshot_and_read_off_loop(
    tmp_path: Path,
) -> None:
    import threading

    ledger = NikaLedger(":memory:")
    bus = OutputEventBus(ledger)
    try:
        from nika.contracts import TaskKind
        from nika.storage.ledger_records import ChildTaskSpec

        parent_id = await _seed_ingress(ledger, "web:snap", "p1", "parent")
        await ledger.mark_task_running(parent_id)
        dec = await ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=parent_id,
                origin_event_id="p1",
                origin_call_id="c1",
                thread_key="web:snap",
                specialist="coder",
                kind=TaskKind.DISPATCH, depth=1,
                prompt="worker job",
            )
        )
        await ledger.settle_delivered(parent_id, 'fm_p', 'done')
        await ledger.mark_task_running(dec.task_id)

        # 1) Agents + activity + turns must come from the same pinned snapshot.
        orig_open = ledger._read_tasks_sync
        settled = {"hit": False}

        def _spy_tasks(
            conn: sqlite3.Connection, sql: str, params: Any = ()
        ) -> Any:
            res = orig_open(conn, sql, params)
            if (
                not settled["hit"]
                and "status IN" in sql
                and params == ("web:snap",)
            ):
                settled["hit"] = True
                conn.execute(
                    "UPDATE tasks SET status = 'done' WHERE task_id = ?",
                    (dec.task_id,),
                )
            return res

        ledger._read_tasks_sync = _spy_tasks  # type: ignore[method-assign]
        app = _make_app(ledger, bus)
        client = await _authed_client(app)
        try:
            body = (await client.get("/api/threads/web:snap/history?include_panels=1")).json()
            assert settled["hit"] is True
            coder = next(
                a for a in body["agents"] if a["specialist"] == "coder"
            )
            assert coder["status"] == "running"
            assert body["thread_activity"]["running"] == 1
            worker_turn = next(
                t for t in body["turns"] if t["task_id"] == dec.task_id
            )
            assert worker_turn["status"] == "running"
            ledger._read_tasks_sync = orig_open  # type: ignore

            # 2) Cold 40-turn window read runs off the event loop.
            for i in range(40):
                tid = await _seed_ingress(
                    ledger, "web:snap", f"bulk_{i}", f"q{i}"
                )
                items = [
                    (
                        "step",
                        {"step": s, "status": "running", "delta": "x" * 64},
                    )
                    for s in range(1, 101)
                ]
                await ledger.append_output_events_batch(
                    thread_key="web:snap",
                    task_id=tid,
                    session_id="s1",
                    specialist="main",
                    items=items,  # type: ignore[arg-type]
                )
                await ledger.settle_delivered(tid, f"fm_{i}", "done")

            from nika.web import http_client_api as hca

            spied_hca: Any = hca
            threads_seen: set[int] = set()
            orig_win = spied_hca.read_projected_window_sync

            def _spy_win(*a: Any, **k: Any) -> Any:
                threads_seen.add(threading.get_ident())
                return orig_win(*a, **k)

            spied_hca.read_projected_window_sync = _spy_win
            loop_tid = threading.get_ident()

            async def _tick_max_for_request() -> float:
                tick_max = 0.0
                running = True

                async def _ticker() -> None:
                    nonlocal tick_max
                    loop = asyncio.get_running_loop()
                    prev = loop.time()
                    while running:
                        await asyncio.sleep(0.001)
                        now = loop.time()
                        tick_max = max(tick_max, now - prev)
                        prev = now

                task = asyncio.create_task(_ticker())
                r = await client.get(
                    "/api/threads/web:snap/history?turn_limit=40"
                )
                running = False
                await task
                assert r.status_code == 200
                return tick_max

            # The read must happen off the loop (checked by `loop_tid` below);
            # best-of-3 on the tick gap so one CI pause (256ms observed) cannot
            # fail the run while a synchronous projection (>=50ms every round)
            # still does. Local best-of-3 ~= 8-10ms.
            tick_runs = [await _tick_max_for_request() for _ in range(3)]
            assert loop_tid not in threads_seen
            assert threads_seen
            assert min(tick_runs) < 0.05, tick_runs
            spied_hca.read_projected_window_sync = orig_win
        finally:
            await client.aclose()
    finally:
        await ledger.close()


def test_blind_agent_report_need_decision_not_latched_terminal() -> None:
    out = _run_node(
        f"import {{ ThreadStore, terminalEventStatus }} from '{_STATIC}thread_store.js';\n"
        "const ev = { kind: 'agent_report', task_id: 'd1', specialist: 'coder',"
        "  seq: 10, payload: { text: 'need approval', report_status: 'need_decision' } };\n"
        "const store = new ThreadStore();\n"
        "store.applySseEvent('web:t', ev);\n"
        "const status = terminalEventStatus(ev);\n"
        "const latch = store.runLatch('web:t', 'd1');\n"
        "store.applySseEvent('web:t', { kind: 'need_decision', task_id: 'd1',"
        "  specialist: 'coder', seq: 11, payload: { approval_id: 'a1', text: 'ok?' } });\n"
        "const stale = store.isStaleRunEvent('web:t', { kind: 'state_sync', task_id: 'd1',"
        "  specialist: 'coder', seq: 12, created_at: '2099-01-01T00:00:01Z',"
        "  payload: { state: 'running' } });\n"
        "process.stdout.write(JSON.stringify({ status, latch, stale }));"
    )
    assert out == {"status": "", "latch": None, "stale": False}


def test_blind_stale_resume_does_not_clear_newer_latch() -> None:
    out = _run_node(
        f"import {{ threadStore }} from '{_STATIC}thread_store.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "threadStore.reset();\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyEvent({ kind: 'task_started', task_id: 't1', specialist: 'main',"
        "  seq: 1, created_at: '2026-01-01T10:00:00Z', payload: { status: 'running' } });\n"
        "feed.applyEvent({ kind: 'final', task_id: 't1', specialist: 'main',"
        "  seq: 90, created_at: '2026-01-01T10:00:05Z', payload: { text: 'done' } });\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 't1', specialist: 'main',"
        "  seq: 60, created_at: '2026-01-01T10:00:02Z', payload: { state: 'resumed' } });\n"
        "const latch = threadStore.runLatch('', 't1');\n"
        "process.stdout.write(JSON.stringify({"
        "  terminal: feed.turns.get('t1').terminal,"
        "  active: [...feed.activeTasks], latchSeq: latch?.seq || 0 }));"
    )
    assert out == {"terminal": True, "active": [], "latchSeq": 90}


def test_blind_historical_backfill_keeps_open_running_and_decision() -> None:
    out = _run_node(
        f"import {{ threadStore }} from '{_STATIC}thread_store.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "threadStore.reset();\n"
        "const approvals = [];\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onApproval: (a) => approvals.push(a?.id || null),\n"
        "});\n"
        "feed.appendUserMessage('optimistic', 't_opt', { specialist: 'main' });\n"
        "feed.applyHistory([\n"
        "  { task_id: 't_old', specialist: 'main', kind: 'ingress', status: 'done', prompt: 'old' },\n"
        "  { task_id: 't_run', specialist: 'coder', kind: 'dispatch', status: 'running', prompt: 'run' },\n"
        "  { task_id: 't_wait', specialist: 'main', kind: 'ingress', status: 'need_decision', prompt: 'wait' },\n"
        "], [\n"
        "  { kind: 'need_decision', task_id: 't_wait', specialist: 'main', seq: 8,\n"
        "    payload: { approval_id: 'ap_live', text: 'approve?' } },\n"
        "], { preserveScroll: true, historicalOnly: true, backfillOpen: true });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  active: [...feed.activeTasks], waiting: [...feed.waitingTasks],\n"
        "  approvalId: feed.approvalId, approvals,\n"
        "  oldHistorical: feed.turns.get('t_old').isHistorical,\n"
        "  runHistorical: Boolean(feed.turns.get('t_run').isHistorical),\n"
        "  waitHistorical: Boolean(feed.turns.get('t_wait').isHistorical),\n"
        "}));"
    )
    assert "t_opt" in out["active"]
    assert "t_run" in out["active"]
    assert out["waiting"] == ["t_wait"]
    assert out["approvalId"] == "ap_live"
    assert out["approvals"][-1] == "ap_live"
    assert out["oldHistorical"] is True
    assert out["runHistorical"] is False
    assert out["waitHistorical"] is False


async def test_blind_wal_history_snapshot_does_not_hold_writer_lock(
    tmp_path: Path,
) -> None:
    import threading

    ledger = NikaLedger(tmp_path / "wal_nolock.db")
    bus = OutputEventBus(ledger)
    try:
        tid = await _seed_ingress(ledger, "web:nl", "e1", "hello")
        await ledger.mark_task_running(tid)
        app = _make_app(ledger, bus)
        client = await _authed_client(app)
        try:
            lock_states: list[bool] = []
            orig = ledger._read_card_agents_sync

            def _spy(conn: Any, tk: str) -> Any:
                lock_states.append(ledger._lock.locked())
                return orig(conn, tk)

            ledger._read_card_agents_sync = _spy  # type: ignore
            r1 = await client.get("/api/threads/web:nl/history?include_panels=1")
            r2 = await client.get(
                "/api/threads/web:nl/history?agents_only=1"
            )
            assert r1.status_code == 200
            assert r2.status_code == 200
            assert len(lock_states) == 2
            assert lock_states == [False, False]

            # Writer can commit on ledger thread while WAL snapshot is open.
            from nika.web import http_client_api as hca

            spied_hca2: Any = hca
            orig_win2 = spied_hca2.read_projected_window_sync
            wrote = threading.Event()
            can_finish = threading.Event()

            def _slow_tasks(*a: Any, **k: Any) -> Any:
                if not wrote.is_set():
                    wrote.set()
                    can_finish.wait(timeout=5)
                return orig_win2(*a, **k)

            spied_hca2.read_projected_window_sync = _slow_tasks
            hist_task = asyncio.create_task(
                client.get("/api/threads/web:nl/history")
            )
            await asyncio.to_thread(wrote.wait, 5)
            await bus.emit(
                thread_key="web:nl",
                task_id=tid,
                session_id="s1",
                specialist="main",
                kind="text_delta",
                payload={"step": 1, "delta": "concurrent"},
            )
            can_finish.set()
            r3 = await hist_task
            spied_hca2.read_projected_window_sync = orig_win2
            assert r3.status_code == 200
            body = r3.json()
            seqs = [e["seq"] for e in body["events"]]
            assert max(seqs, default=0) <= body["activity_seq"]
        finally:
            await client.aclose()
    finally:
        await ledger.close()
