"""Issue #72 frontend phase FSM, hot-path dirty checks, and Chromium CDP."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import socket
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from nika.contracts import ReplyKind, ReplyTarget, TaskKind, TaskStatus
from nika.core.tools import NikaToolRuntime
from nika.im.feishu import FeishuAdapter
from nika.runtime.scheduler import NikaScheduler
from nika.storage.ledger_records import ChildTaskSpec
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import (
    build_ledger_store,
    make_minimal_packs,
    make_scheduler_deps,
    run_web_module,
)
from tests.support.browser import chromium_bin
from tests.support.wait import wait_until

STATIC_DIR = Path(__file__).resolve().parents[1] / "src" / "nika" / "web" / "static"
STATIC = STATIC_DIR.as_uri() + "/"


def test_frontend_phase_bfs_monotonic_no_regression() -> None:
    out = run_web_module(
        f"import {{ FeedView }} from '{STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "let now = 1000;\n"
        "feed.clock = () => now;\n"
        "let violations = 0;\n"
        "let visited = 0;\n"
        "const seen = new Set();\n"
        "const actions = [\n"
        "  ['queued', (id) => feed.applyEvent({ kind: 'state_sync', task_id: id, specialist: 'coder', payload: { state: 'queued', queue_position: 2 } })],\n"
        "  ['running', (id) => feed.applyEvent({ kind: 'state_sync', task_id: id, specialist: 'coder', payload: { state: 'running' } })],\n"
        "  ['late_async', (id) => feed.applyEvent({ kind: 'state_sync', task_id: id, specialist: 'coder', payload: { state: 'queued', mode: 'async', queue_position: 3 } })],\n"
        "  ['ttft', (id) => feed.applyEvent({ kind: 'step', task_id: id, specialist: 'coder', payload: { step: 1, status: 'running' } })],\n"
        "  ['retry', (id) => feed.applyEvent({ kind: 'step', task_id: id, specialist: 'coder', payload: { step: 1, status: 'retry', attempt: 2 } })],\n"
        "  ['tool', (id) => feed.applyEvent({ kind: 'step', task_id: id, specialist: 'coder', payload: { step: 2, channel: 'tool_call', name: 'bash' } })],\n"
        "  ['old_tool', (id) => feed.applyEvent({ kind: 'step', task_id: id, specialist: 'coder', payload: { step: 1, tools: [{ index: 0, name: 'read', done: true }] } })],\n"
        "  ['delta', (id) => feed.applyEvent({ kind: 'text_delta', task_id: id, specialist: 'coder', payload: { step: 2, delta: 'hi' } })],\n"
        "  ['final', (id) => feed.applyEvent({ kind: 'final', task_id: id, specialist: 'coder', payload: { text: 'done' } })],\n"
        "];\n"
        "function dfs(seq) {\n"
        "  visited++;\n"
        "  const key = seq.join(',');\n"
        "  if (seen.has(key)) return;\n"
        "  seen.add(key);\n"
        "  for (let i = 0; i < 8; i++) {\n"
        "    const id = 't' + (i % 3);\n"
        "    const prev = feed.taskProgress.get(id);\n"
        "    const snap = prev ? { phase: prev.phase, rank: prev.phaseRank, wait: prev.waitSince, att: prev.attempts } : null;\n"
        "    const [name, fn] = actions[i];\n"
        "    now += 150;\n"
        "    fn(id);\n"
        "    const cur = feed.taskProgress.get(id);\n"
        "    if (snap && cur) {\n"
        "      if (cur.waitSince < snap.wait) violations++;\n"
        "      if (cur.attempts < snap.att) violations++;\n"
        "      if (snap.phase === 'terminal' && cur.phase !== 'terminal') violations++;\n"
        "      if (name === 'late_async' && snap.rank >= 2 && cur.phase === 'queued') violations++;\n"
        "      if (name === 'running' && snap.rank >= 3 && cur.phase === 'running') violations++;\n"
        "      if (name === 'old_tool' && snap.phase === 'ttft' && cur.phase === 'tool') violations++;\n"
        "    }\n"
        "    if (seq.length < 3) dfs([...seq, name]);\n"
        "  }\n"
        "}\n"
        "dfs([]);\n"
        "feed.reset();\n"
        "process.stdout.write(JSON.stringify({ visited, violations }));"
    )
    assert out["visited"] > 100
    assert out["violations"] == 0


def test_stopwatch_retry_stale_tool_and_cleanup() -> None:
    out = run_web_module(
        f"import {{ FeedView }} from '{STATIC}turns.js';\n"
        f"import {{ setRunningUi }} from '{STATIC}controls.js';\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r, l) => setRunningUi(fakeDoc, r, l),\n"
        "});\n"
        "let now = 5000;\n"
        "globalThis.performance = { now: () => now };\n"
        "feed.clock = () => now;\n"
        "const state = fakeDoc.getElementById('runState');\n"
        "const labels = [];\n"
        "const emit = (kind, payload, seq) => {\n"
        "  feed.applyEvent({ kind, task_id: 'c1', specialist: 'coder', seq, payload });\n"
        "  labels.push(state.textContent);\n"
        "};\n"
        "emit('state_sync', { state: 'queued', mode: 'async', queue_position: 2 }, 1);\n"
        "const note = feed.sysLines.map((e) => e.textContent).find((t) => t.includes('异步排队')) || '';\n"
        "const timerStarted = Boolean(feed.stopwatchTimer);\n"
        "now = 6400; feed.tickStopwatch();\n"
        "const queuedTick = state.textContent;\n"
        "emit('state_sync', { state: 'running' }, 101);\n"
        "emit('state_sync', { state: 'queued', mode: 'async', queue_position: 2 }, 102);\n"
        "const afterLateQueued = state.textContent;\n"
        "emit('step', { step: 1, status: 'running' }, 103);\n"
        "now = 7000; feed.tickStopwatch();\n"
        "const ttftTick = state.textContent;\n"
        "const view = feed.turns.get('c1');\n"
        "const stepTick = view.steps.toggle.textContent;\n"
        "emit('step', { step: 1, status: 'retry', attempt: 2 }, 104);\n"
        "const retryLabel = view.steps.toggle.textContent;\n"
        "emit('step', { step: 1, status: 'running' }, 105);\n"
        "const retryPreserved = view.steps.toggle.textContent;\n"
        "emit('step', { step: 2, channel: 'tool_call', name: 'bash' }, 106);\n"
        "now = 8300; feed.tickStopwatch();\n"
        "const toolTick = state.textContent;\n"
        "emit('step', { step: 1, tools: [{ index: 0, name: 'read', done: true }] }, 107);\n"
        "const afterOldSettled = state.textContent;\n"
        "emit('final', { text: 'ok' }, 108);\n"
        "const timerAfterFinal = Boolean(feed.stopwatchTimer);\n"
        "const idleText = state.textContent;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  note, timerStarted, queuedTick, afterLateQueued, ttftTick, stepTick,\n"
        "  retryLabel, retryPreserved, toolTick, afterOldSettled,\n"
        "  timerAfterFinal, idleText,\n"
        "}));"
    )
    assert "全局排位 #2" in out["note"]
    assert out["timerStarted"] is True
    assert "全局排队 #2 1s…" in out["queuedTick"]
    assert "queued" not in out["afterLateQueued"]
    # Stage stopwatch resets on phase switch (ttft at 6400ms, tool at 7000ms).
    assert "等待首字 0s…" in out["ttftTick"]
    assert "等待首字" in out["stepTick"] and "s…" in out["stepTick"]
    assert "第 2 次重试" in out["retryLabel"]
    assert "等待首字（第 2 次重试）" in out["retryPreserved"]
    assert "running" not in out["retryPreserved"]
    assert "执行工具 bash 1s…" in out["toolTick"]
    assert "执行工具 bash" in out["afterOldSettled"]
    assert out["timerAfterFinal"] is False
    assert out["idleText"] == ""


def test_multi_specialist_streaming_no_flip_and_dirty_attrs() -> None:
    out = run_web_module(
        f"import {{ FeedView }} from '{STATIC}turns.js';\n"
        f"import {{ setRunningUi }} from '{STATIC}controls.js';\n"
        "const rafs = mockAnimationFrames();\n"
        "let attrWrites = 0;\n"
        "const send = fakeDoc.getElementById('sendBtn');\n"
        "const origSet = send.setAttribute.bind(send);\n"
        "send.setAttribute = (k, v) => { attrWrites++; origSet(k, v); };\n"
        "const labels = [];\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r, l) => { labels.push(l); setRunningUi(fakeDoc, r, l); },\n"
        "});\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'm1', specialist: 'main', seq: 1, payload: { state: 'running' } });\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'c1', specialist: 'coder', seq: 2, payload: { state: 'queued', mode: 'async', queue_position: 2 } });\n"
        "const beforeStreamCalls = labels.length;\n"
        "const beforeStreamAttrs = attrWrites;\n"
        "for (let i = 0; i < 100; i++) {\n"
        "  feed.applyEvent({ kind: 'text_delta', task_id: 'm1', specialist: 'main', seq: 10 + i * 2, payload: { delta: 'm' } });\n"
        "  feed.applyEvent({ kind: 'text_delta', task_id: 'c1', specialist: 'coder', seq: 11 + i * 2, payload: { delta: 'c' } });\n"
        "}\n"
        "for (const fn of [...rafs.values()]) fn();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  finalLabel: fakeDoc.getElementById('runState').textContent,\n"
        "  extraRunningCalls: labels.length - beforeStreamCalls,\n"
        "  streamAttrWrites: attrWrites - beforeStreamAttrs,\n"
        "  distinctLabels: [...new Set(labels)],\n"
        "}));"
    )
    assert out["finalLabel"] in (
        "main · 运行中", "coder · 运行中"
    ) or "coder" in out["finalLabel"]
    assert out["extraRunningCalls"] <= 2
    assert out["streamAttrWrites"] == 0
    assert len(out["distinctLabels"]) <= 3


def test_step_raf_coalescing_and_terminal_sync_flush() -> None:
    out = run_web_module(
        f"import {{ FeedView }} from '{STATIC}turns.js';\n"
        "const rafs = mockAnimationFrames();\n"
        "const feed = makeFeedView(FeedView);\n"
        "let filters = 0;\n"
        "const origFilter = feed.applyFilter.bind(feed);\n"
        "feed.applyFilter = () => { filters++; origFilter(); };\n"
        "for (let i = 0; i < 200; i++) {\n"
        "  feed.applyEvent({\n"
        "    kind: 'step', task_id: 't1', specialist: 'coder', seq: i + 1,\n"
        "    payload: { step: 1, channel: 'tool_call', index: i, name: 'read', delta: '{}' },\n"
        "  });\n"
        "}\n"
        "const beforeFlush = filters;\n"
        "for (const fn of [...rafs.values()]) fn();\n"
        "const afterFlush = filters;\n"
        "feed.applyEvent({ kind: 'final', task_id: 't1', seq: 999, payload: { text: 'done' } });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  beforeFlush, afterFlush, activeAfterFinal: feed.activeTasks.size,\n"
        "}));"
    )
    assert out["beforeFlush"] == 0
    assert out["afterFlush"] == 1
    assert out["activeAfterFinal"] == 0


def test_dispatch_card_duration_and_titlebar_stage_preserved() -> None:
    out = run_web_module(
        f"import {{ DispatchCard }} from '{STATIC}dispatch_card.js';\n"
        f"import {{ FeedView }} from '{STATIC}turns.js';\n"
        f"import {{ ThreadNavigator }} from '{STATIC}thread_nav.js';\n"
        "const card = new DispatchCard(fakeDoc);\n"
        "card.update({ status: 'queued', createdAt: '2026-12-12T00:00:00Z' });\n"
        "const queuedDur = card.durationText();\n"
        "const started = new Date(Date.now() - 2500).toISOString();\n"
        "card.update({ status: 'running', startedAt: started });\n"
        "const runDur = parseFloat(card.durationText());\n"
        "const completed = new Date(Date.now() - 500).toISOString();\n"
        "card.update({ status: 'done', startedAt: started, completedAt: completed });\n"
        "const doneDur = parseFloat(card.durationText());\n"
        "const feed = makeFeedView(FeedView);\n"
        "const row = { thread_key: 'web:g', active_task_id: 'c1', last_specialist: 'coder' };\n"
        "const model = { byKey: new Map([['web:g', row]]), select() {}, titleFor: () => 'g' };\n"
        "const nav = new ThreadNavigator('web:g', {\n"
        "  doc: fakeDoc, model, feed, sidebar: { renderContainer() {} },\n"
        "});\n"
        "feed.hooks.onRunning = (r, l) => nav.syncRunningUi(r, l);\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'c1', specialist: 'coder', seq: 1, payload: { state: 'running' } });\n"
        "feed.applyEvent({ kind: 'step', task_id: 'c1', specialist: 'coder', seq: 2, payload: { step: 1, status: 'running' } });\n"
        "nav.syncTitlebar();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  queuedDur, runDur, doneDur,\n"
        "  topLabel: fakeDoc.getElementById('runState').textContent,\n"
        "}));"
    )
    assert out["queuedDur"] == "—"
    assert 2.0 <= out["runDur"] <= 3.5
    assert 1.8 <= out["doneDur"] <= 2.5
    assert "等待首字" in out["topLabel"]
    assert "· active" not in out["topLabel"]


def test_slow_history_aba_and_stale_sse_do_not_clobber_live_stage() -> None:
    out = run_web_module(
        f"import {{ FeedView }} from '{STATIC}turns.js';\n"
        f"import {{ ThreadSession }} from '{STATIC}session.js';\n"
        f"import {{ setRunningUi }} from '{STATIC}controls.js';\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r, l) => setRunningUi(fakeDoc, r, l),\n"
        "});\n"
        "let now = 1000;\n"
        "feed.clock = () => now;\n"
        "const pending = [];\n"
        "const sources = [];\n"
        "const sess = new ThreadSession({\n"
        "  fetchImpl: (url) => new Promise((resolve) => {\n"
        "    const tk = decodeURIComponent(url.split('/threads/')[1].split('/')[0]);\n"
        "    pending.push({ tk, resolve });\n"
        "  }),\n"
        "  eventSourceFactory: () => {\n"
        "    const s = { onopen: null, onmessage: null, onerror: null, close() {} };\n"
        "    sources.push(s); return s;\n"
        "  },\n"
        "});\n"
        "const hist = [];\n"
        "const handlers = {\n"
        "  onHistory: (d) => { hist.push(d.tk); sess.noteSeq(d.latest_seq || 0); },\n"
        "  onEvent: (ev) => feed.applyEvent(ev),\n"
        "  onConnState: () => {},\n"
        "};\n"
        "const okResp = (tk, seq) => ({ ok: true, json: async () => ({ tk, latest_seq: seq, turns: [], events: [] }) });\n"
        "const pA1 = sess.open('web:a', handlers);\n"
        "const pB = sess.open('web:b', handlers);\n"
        "const pA2 = sess.open('web:a', handlers);\n"
        "// Resolve newest A first, then stale first A and B out of order (ABA).\n"
        "pending[2].resolve(okResp('web:a_new', 50));\n"
        "await pA2;\n"
        "pending[1].resolve(okResp('web:b_stale', 10));\n"
        "await pB;\n"
        "const src = sources[sources.length - 1];\n"
        "sess.noteSeq(100);\n"
        "src.onopen?.();\n"
        "src.onmessage({ data: JSON.stringify({ kind: 'state_sync', task_id: 't1', specialist: 'coder', seq: 101, payload: { state: 'running' } }) });\n"
        "src.onmessage({ data: JSON.stringify({ kind: 'step', task_id: 't1', specialist: 'coder', seq: 102, payload: { step: 1, status: 'running' } }) });\n"
        "// Late stale SSE frame from old snapshot seq=55 must be dropped.\n"
        "src.onmessage({ data: JSON.stringify({ kind: 'state_sync', task_id: 't1', specialist: 'coder', seq: 55, payload: { state: 'queued', queue_position: 9 } }) });\n"
        "now = 3500;\n"
        "feed.tickStopwatch();\n"
        "const label = fakeDoc.getElementById('runState').textContent;\n"
        "const waitSince = feed.taskProgress.get('t1').waitSince;\n"
        "sess.close();\n"
        "feed.reset();\n"
        "pending[0].resolve(okResp('web:a_stale_first', 5));\n"
        "await pA1;\n"
        "process.stdout.write(JSON.stringify({ hist, label, waitSince }));"
    )
    assert out["hist"] == ["web:a_new"]
    assert "等待首字 2s…" in out["label"]
    assert out["waitSince"] == 1000


# ---------------------------------------------------------------------------
# Real Headless Chromium CDP smoke test (isolated tmp DB + NIKA_HOME)
# ---------------------------------------------------------------------------


class _Cdp:
    def __init__(self, ws: Any) -> None:
        self.ws = ws
        self.seq = 0
        self.exceptions: list[str] = []
        self.console_errors: list[str] = []
        self.emitted: list[str] = []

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
                    str(
                        detail.get("exception", {}).get(
                            "description", detail.get("text")
                        )
                    )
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
        if "exceptionDetails" in res:
            raise RuntimeError(str(res["exceptionDetails"]))
        return res.get("result", {}).get("value")

    async def wait_for(self, expr: str, max_wait: float = 40.0) -> Any:
        async def _probe() -> Any:
            try:
                return await self.eval(expr)
            except RuntimeError:
                return None

        try:
            return await wait_until(
                _probe, timeout_sec=max_wait, interval=0.05, desc=expr
            )
        except TimeoutError:
            diag = ""
            try:
                diag = str(await self.eval(
                    "JSON.stringify({url: location.href, ready: document.readyState, "
                    "loginCls: document.getElementById('loginView')?.className, "
                    "appCls: document.getElementById('appView')?.className, "
                    "conn: document.getElementById('connState')?.textContent, "
                    "runState: document.getElementById('runState')?.textContent, "
                    "activeTab: document.querySelector('.agent-tab.active')?.dataset?.agent, "
                    "steps: [...document.querySelectorAll('.steps-toggle')].map(e => e.textContent), "
                    "turns: document.querySelectorAll('.turn').length, "
                    "sys: [...document.querySelectorAll('.sys-line')].slice(-8).map(e => e.textContent)})"
                ))
            except Exception as exc:
                diag = str(exc)
            raise AssertionError(
                f"CDP wait_for timed out ({max_wait}s): {expr} | diag={diag} "
                f"| emitted={self.emitted[-12:]} "
                f"| exc={self.exceptions} | console={self.console_errors}"
            ) from None


async def _focus_coder_tab(cdp: _Cdp) -> None:
    """Activate the coder specialist tab and wait until focus sticks on it."""
    await cdp.wait_for(
        "Boolean(document.querySelector('.agent-tab[data-agent=coder]'))"
    )

    async def _focused() -> bool:
        active = await cdp.eval(
            "document.querySelector('.agent-tab.active')?.dataset?.agent || ''"
        )
        if active == "coder":
            return True
        await cdp.eval(
            "document.querySelector('.agent-tab[data-agent=coder]')?.click(); true"
        )
        return False

    focused: bool = await wait_until(
        _focused,
        timeout_sec=30.0,
        interval=0.05,
        desc="coder agent tab active",
    )
    assert focused


@pytest.mark.skipif(
    chromium_bin() is None, reason="chromium missing"
)
async def test_chromium_cdp_dispatch_stages_stopwatch_reconnect_and_perf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import websockets

    nika_home = tmp_path / "nika_home"
    nika_home.mkdir()
    monkeypatch.setenv("NIKA_HOME", str(nika_home))
    storage = build_ledger_store(tmp_path / "cdp.db")
    ledger = storage.ledger
    deps = make_scheduler_deps(
        storage,
        object(),
        NikaToolRuntime(),
        packs=make_minimal_packs(),
    )
    sched = NikaScheduler(deps)
    bus = deps.event_bus
    assert bus is not None
    tk = "web:cdp_issue72"
    parent = await ledger.create_card_agent_task(
        ChildTaskSpec(
            parent_task_id=None,
            origin_event_id="ev_p",
            origin_call_id=None,
            thread_key=tk,
            kind=TaskKind.INGRESS,
            specialist="main",
            depth=0,
            prompt="CDP parent",
            reply_target=ReplyTarget(ReplyKind.WEB_ONLY),
        )
    )
    await ledger.mark_task_running(parent.task_id)
    cdp_child = await ledger.create_card_agent_task(
        ChildTaskSpec(
            parent_task_id=parent.task_id,
            origin_event_id="ev_p",
            origin_call_id="mp_cdp",
            thread_key=tk,
            kind=TaskKind.DISPATCH,
            specialist="coder",
            depth=0,
            prompt="只读审计 scheduler.py",
        )
    )
    auth = SingleUserAuth.from_plaintext("cdp-pass")
    token = auth.login("127.0.0.1", "cdp-pass").token
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=sched, allowlist=frozenset()
            ),
            auth=auth,
            ledger=ledger,
            scheduler=sched,
            event_bus=bus,
            memory_dir=nika_home / "memory",
        )
    )
    serve_sock = socket.socket()
    serve_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    serve_sock.bind(("127.0.0.1", 0))
    port = serve_sock.getsockname()[1]
    serve_sock.listen(64)
    serve_sock.set_inheritable(True)
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="error",
            lifespan="off",
        )
    )
    serve_task = asyncio.create_task(server.serve(sockets=[serve_sock]))
    with socket.socket() as cs:
        cs.bind(("127.0.0.1", 0))
        chrome_port = cs.getsockname()[1]
    profile = tmp_path / "chrome_profile"
    chrome = await asyncio.to_thread(
        subprocess.Popen,
        [
            chromium_bin() or "chromium",
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            f"--user-data-dir={profile}",
            f"--remote-debugging-port={chrome_port}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    report: dict[str, Any] = {}
    try:
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.02)
        base = f"http://127.0.0.1:{port}"
        ws_url = ""
        async with httpx.AsyncClient() as hc:
            for _ in range(100):
                try:
                    targets = (
                        await hc.get(f"http://127.0.0.1:{chrome_port}/json")
                    ).json()
                    page = next(
                        (t for t in targets if t.get("type") == "page"), None
                    )
                    if page:
                        ws_url = page["webSocketDebuggerUrl"]
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.05)
        assert ws_url, "Chromium CDP did not start"

        async with websockets.connect(
            ws_url, max_size=32 * 1024 * 1024
        ) as ws:
            cdp = _Cdp(ws)
            await cdp.cmd("Page.enable")
            await cdp.cmd("Runtime.enable")
            await cdp.cmd("Network.enable")
            await cdp.cmd("Performance.enable")
            await cdp.cmd(
                "Network.setCookie",
                {
                    "name": "nika_session",
                    "value": token,
                    "domain": "127.0.0.1",
                    "path": "/",
                },
            )
            await cdp.cmd(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": 1280, "height": 800,
                    "deviceScaleFactor": 1, "mobile": False,
                },
            )
            await cdp.cmd(
                "Page.navigate", {"url": f"{base}/#{tk}"}
            )
            await cdp.wait_for(
                "document.readyState === 'complete' && document.getElementById('appView') && !document.getElementById('appView').classList.contains('hidden')"
            )
            await cdp.wait_for(
                "document.getElementById('connState').textContent === '已连接'"
            )
            await cdp.eval(
                f"window.__cid = {json.dumps(cdp_child.task_id)};"
                "window.__longTasks = [];"
                "window.__attrMuts = 0;"
                "new PerformanceObserver((l) => {"
                "  for (const e of l.getEntries()) window.__longTasks.push(e.duration);"
                "}).observe({ entryTypes: ['longtask'] });"
                "new MutationObserver((ms) => { window.__attrMuts += ms.length; })"
                ".observe(document.getElementById('sendBtn'), { attributes: true });"
                "true"
            )

            emitted: list[str] = []
            cdp.emitted = emitted

            async def emit(
                kind: str,
                payload: dict[str, Any],
                *,
                task_id: str = "",
                specialist: str = "coder",
            ) -> None:
                emitted.append(
                    f"{specialist}:{kind}:{json.dumps(payload, ensure_ascii=False)[:120]}"
                )
                await bus.emit(
                    thread_key=tk,
                    task_id=task_id or cdp_child.task_id,
                    session_id="sess_cdp",
                    specialist=specialist,
                    kind=kind,  # type: ignore[arg-type]
                    payload=payload,
                )

            await emit(
                "task_started",
                {
                    "kind": "dispatch",
                    "sender": "agent",
                    "sender_specialist": "main",
                    "prompt": "只读审计 scheduler.py",
                    "status": "queued",
                    "queue_position": 2,
                    "dispatch": {
                        "goal": "只读审计 scheduler.py",
                        "files": ["src/nika/runtime/scheduler.py"],
                        "constraints": "只读",
                        "acceptance": "",
                        "mode": "async",
                        "truncated": False,
                    },
                },
            )
            await emit(
                "state_sync",
                {"state": "queued", "mode": "async", "queue_position": 2},
            )
            await cdp.wait_for(
                "document.getElementById('runState').textContent.includes('main · 运行中')",
                max_wait=30.0,
            )
            main_view_lbl = await cdp.eval(
                "document.getElementById('runState').textContent"
            )
            assert main_view_lbl == "main · 运行中", main_view_lbl
            await emit(
                "state_sync",
                {"state": "switched", "specialist": "coder", "source": "dispatch"},
            )
            await _focus_coder_tab(cdp)
            await cdp.wait_for(
                "document.getElementById('runState').textContent.includes('全局排队 #2')"
            )
            queued_dur = await cdp.eval(
                "document.querySelector('.dispatch-card .dispatch-duration').textContent"
            )
            assert "—" in queued_dur
            assert "0.1s" not in queued_dur
            q1 = await cdp.eval("document.getElementById('runState').textContent")
            await cdp.wait_for(
                "Number(document.getElementById('runState').textContent.match('([0-9.]+)s')?.[1] || 0) > "
                f"{_elapsed(q1)}",
                max_wait=30.0,
            )
            q2 = await cdp.eval("document.getElementById('runState').textContent")
            assert _elapsed(q2) > _elapsed(q1), (q1, q2)

            await emit("state_sync", {"state": "running"})
            await emit(
                "state_sync",
                {"state": "queued", "mode": "async", "queue_position": 2},
            )
            await cdp.wait_for(
                "!document.getElementById('runState').textContent.includes('全局排队')",
                max_wait=30.0,
            )
            late_label = await cdp.eval(
                "document.getElementById('runState').textContent"
            )
            assert "全局排队" not in late_label

            await emit("step", {"step": 1, "status": "running"})
            await cdp.wait_for(
                "document.getElementById('runState').textContent.includes('等待首字')"
            )
            await asyncio.sleep(0.45)
            ttft1 = await cdp.eval(
                "document.getElementById('runState').textContent"
            )
            assert "等待首字" in ttft1
            await emit("step", {"step": 1, "status": "retry", "attempt": 2})
            await cdp.wait_for(
                "document.querySelector(`.turn[data-task-id=${window.__cid}] .steps-toggle`)?.textContent.includes('第 2 次重试')"
            )
            retry_lbl = await cdp.eval(
                "document.querySelector(`.turn[data-task-id=${window.__cid}] .steps-toggle`).textContent"
            )
            assert "第 2 次重试" in retry_lbl
            await emit("step", {"step": 1, "status": "running"})
            await cdp.wait_for(
                "document.querySelector(`.turn[data-task-id=${window.__cid}] .steps-toggle`)?.textContent.includes('等待首字（第 2 次重试）')"
            )
            await asyncio.sleep(0.3)
            retry2_lbl = await cdp.eval(
                "document.querySelector(`.turn[data-task-id=${window.__cid}] .steps-toggle`).textContent"
            )
            assert "第 2 次重试" in retry2_lbl
            assert "· 运行中" not in retry2_lbl

            await emit(
                "step", {"step": 2, "channel": "tool_call", "name": "bash"}
            )
            await cdp.wait_for(
                "document.getElementById('runState').textContent.includes('执行工具 bash')"
            )
            await asyncio.sleep(0.35)
            tool_lbl = await cdp.eval(
                "document.getElementById('runState').textContent"
            )
            assert "执行工具 bash" in tool_lbl
            assert _elapsed(tool_lbl) >= _elapsed(ttft1)

            await ledger.settle_delivered(
                parent.task_id, "fm_parent", "parent done"
            )
            await emit(
                "state_sync",
                {"state": "settled", "source": "system"},
                task_id=parent.task_id,
                specialist="main",
            )
            # Real browser reload / SSE reconnect of SAME running child task.
            child_row = await ledger.get_task(cdp_child.task_id)
            assert child_row is not None and child_row.status == TaskStatus.QUEUED
            await ledger.mark_task_running(cdp_child.task_id)
            await cdp.cmd("Page.reload")
            await cdp.wait_for(
                "document.readyState === 'complete' && document.getElementById('appView') && !document.getElementById('appView').classList.contains('hidden')"
            )
            await cdp.wait_for(
                "document.getElementById('connState').textContent === '已连接'"
            )
            await emit(
                "state_sync",
                {"state": "switched", "specialist": "coder", "source": "dispatch"},
                task_id=cdp_child.task_id,
            )
            await _focus_coder_tab(cdp)
            await emit(
                "state_sync", {"state": "running"},
                task_id=cdp_child.task_id,
            )
            await cdp.wait_for(
                "document.querySelector('.agent-tab.active')?.dataset?.agent === 'coder'"
                " && document.getElementById('runState').textContent.includes('coder')"
            )
            await emit(
                "step", {"step": 1, "channel": "tool_call", "name": "bash"},
                task_id=cdp_child.task_id,
            )
            await cdp.wait_for(
                "document.getElementById('runState').textContent.includes('执行工具 bash')"
            )
            await cdp.eval(
                "window.__longTasks = [];"
                "window.__attrMuts = 0;"
                "new PerformanceObserver((l) => {"
                "  for (const e of l.getEntries()) window.__longTasks.push(e.duration);"
                "}).observe({ entryTypes: ['longtask'] });"
                "new MutationObserver((ms) => { window.__attrMuts += ms.length; })"
                ".observe(document.getElementById('sendBtn'), { attributes: true });"
                "true"
            )
            await cdp.wait_for(
                "/执行工具/.test(document.getElementById('runState').textContent) && "
                "Number(document.getElementById('runState').textContent.match('([0-9.]+)s')?.[1] || 0) > 0",
                max_wait=30.0,
            )
            reconn_lbl = await cdp.eval(
                "document.getElementById('runState').textContent"
            )
            assert "执行工具" in reconn_lbl
            assert _elapsed(reconn_lbl) > 0.0

            # Streaming hot path: 600 deltas + 200 step tool events.
            m0 = await cdp.cmd("Performance.getMetrics")
            mut0 = await cdp.eval("window.__attrMuts")
            for i in range(200):
                await emit(
                    "step",
                    {
                        "step": 1, "channel": "tool_call",
                        "index": i, "name": "read", "delta": "{}",
                    },
                    task_id=cdp_child.task_id,
                )
            for _ in range(600):
                await emit(
                    "text_delta", {"step": 1, "delta": "token "},
                    task_id=cdp_child.task_id,
                )
            await cdp.wait_for(
                "document.body.innerText.includes('token')",
                max_wait=30.0,
            )
            m1 = await cdp.cmd("Performance.getMetrics")
            mut1 = await cdp.eval("window.__attrMuts")
            layouts = _metric(m1, "LayoutCount") - _metric(m0, "LayoutCount")
            stream_attr_muts = mut1 - mut0

            # Mobile viewport check (390x844): click coder tab -> card fits.
            await cdp.eval(
                'document.querySelector(\'[data-agent="coder"]\')?.click(); true'
            )
            await cdp.wait_for(
                "(() => { const c = document.querySelector('.dispatch-card'); "
                "return c && c.getBoundingClientRect().width > 0; })()"
            )
            await cdp.cmd(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": 390, "height": 844,
                    "deviceScaleFactor": 2, "mobile": True,
                },
            )
            await cdp.wait_for(
                "document.querySelector('.dispatch-card').getBoundingClientRect().width <= window.innerWidth",
                max_wait=30.0,
            )
            mobile = await cdp.eval(
                "(() => { const c = document.querySelector('.dispatch-card');"
                "const r = c.getBoundingClientRect();"
                "return { right: r.right, vw: window.innerWidth,"
                "overflow: document.documentElement.scrollWidth > window.innerWidth + 1 }; })()"
            )
            assert 0 < mobile["right"] <= mobile["vw"] + 1, mobile
            assert mobile["overflow"] is False

            await ledger.settle_delivered(
                cdp_child.task_id, "fm_cdp", "cdp done"
            )
            await emit("final", {"text": "done"}, task_id=cdp_child.task_id)
            await cdp.wait_for(
                "document.getElementById('runState').textContent === ''"
            )
            stop_hidden = await cdp.eval(
                "document.getElementById('stopBtn').classList.contains('hidden')"
            )
            assert stop_hidden is True
            long_tasks = await cdp.eval("window.__longTasks")
            assert cdp.exceptions == []
            assert cdp.console_errors == []
            assert stream_attr_muts <= 2
            report = {
                "q1": q1,
                "q2": q2,
                "ttft": ttft1,
                "retry": retry2_lbl,
                "tool": tool_lbl,
                "reconnect": reconn_lbl,
                "stream_layouts": layouts,
                "stream_send_btn_attr_mutations": stream_attr_muts,
                "long_tasks_count": len(long_tasks),
                "max_long_task_ms": max(long_tasks, default=0),
                "mobile_viewport": mobile,
            }
            print("CDP_REPORT:", json.dumps(report, ensure_ascii=False))
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(chrome.pid, signal.SIGKILL)
        await asyncio.to_thread(chrome.wait)
        server.should_exit = True
        await asyncio.gather(serve_task, return_exceptions=True)
        serve_sock.close()
        await sched.close()
        await storage.close()
    assert report


def _elapsed(label: str) -> float:
    import re

    m = re.search(r"(\d+(?:\.\d+)?)s", label)
    return float(m.group(1)) if m else -1.0


def _metric(res: dict[str, Any], name: str) -> float:
    for item in res.get("metrics", []):
        if item.get("name") == name:
            return float(item.get("value") or 0)
    return 0.0



def test_filtered_visible_running_not_stolen_by_hidden_waiting() -> None:
    out = run_web_module(
        f"import {{ FeedView }} from '{STATIC}turns.js';\n"
        "const rafs = mockAnimationFrames();\n"
        "let agent = 'main';\n"
        "let label = '';\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  activeAgent: () => agent,\n"
        "  onRunning: (r, l) => { label = l; },\n"
        "});\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'c1', specialist: 'coder', seq: 1, payload: { state: 'queued', queue_position: 2 } });\n"
        "feed.applyEvent({ kind: 'text_delta', task_id: 'm1', specialist: 'main', seq: 2, payload: { delta: 'hello' } });\n"
        "for (const fn of [...rafs.values()]) fn();\n"
        "const mainFiltered = label;\n"
        "agent = 'coder';\n"
        "feed.applyFilter();\n"
        "feed.syncRunning({ force: true });\n"
        "process.stdout.write(JSON.stringify({ mainFiltered, coderFiltered: label }));"
    )
    assert out["mainFiltered"] == "main · 运行中"
    assert "coder · 全局排队 #2" in out["coderFiltered"]


def test_retired_queue_turn_clears_active_and_stops_stopwatch() -> None:
    out = run_web_module(
        f"import {{ FeedView }} from '{STATIC}turns.js';\n"
        "let running = null;\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r) => { running = r; },\n"
        "});\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'c1', specialist: 'coder', seq: 1, payload: { state: 'queued', mode: 'async', queue_position: 2 } });\n"
        "const activeBefore = feed.activeTasks.size;\n"
        "const timerBefore = Boolean(feed.stopwatchTimer);\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'c1', specialist: 'coder', seq: 2, payload: { state: 'queue_updated', op: 'deleted', task_id: 'c1' } });\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'c1', specialist: 'coder', seq: 3, payload: { state: 'running' } });\n"
        "feed.applyEvent({ kind: 'step', task_id: 'c1', specialist: 'coder', seq: 4, payload: { step: 1, status: 'running' } });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  activeBefore, timerBefore,\n"
        "  activeAfter: feed.activeTasks.size,\n"
        "  timerAfter: Boolean(feed.stopwatchTimer),\n"
        "  running,\n"
        "}));"
    )
    assert out["activeBefore"] == 1
    assert out["timerBefore"] is True
    assert out["activeAfter"] == 0
    assert out["timerAfter"] is False
    assert out["running"] is False


def test_late_delta_after_terminal_or_approval_never_resurrects_active() -> None:
    out = run_web_module(
        f"import {{ FeedView }} from '{STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyEvent({ kind: 'text_delta', task_id: 't_done', specialist: 'coder', seq: 1, payload: { delta: 'a' } });\n"
        "feed.applyEvent({ kind: 'final', task_id: 't_done', specialist: 'coder', seq: 2, payload: { text: 'done' } });\n"
        "feed.applyEvent({ kind: 'text_delta', task_id: 't_done', specialist: 'coder', seq: 3, payload: { delta: 'late' } });\n"
        "const doneActive = feed.activeTasks.has('t_done');\n"
        "feed.applyEvent({ kind: 'step', task_id: 't_nd', specialist: 'coder', seq: 4, payload: { step: 1, status: 'running' } });\n"
        "feed.applyEvent({ kind: 'need_decision', task_id: 't_nd', specialist: 'coder', seq: 5, payload: { text: 'approve?' } });\n"
        "feed.applyEvent({ kind: 'text_delta', task_id: 't_nd', specialist: 'coder', seq: 6, payload: { delta: 'late' } });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  doneActive,\n"
        "  ndActive: feed.activeTasks.has('t_nd'),\n"
        "  ndWaiting: feed.waitingTasks.has('t_nd'),\n"
        "  ndPhase: feed.taskProgress.get('t_nd')?.phase,\n"
        "}));"
    )
    assert out["doneActive"] is False
    assert out["ndActive"] is False
    assert out["ndWaiting"] is True
    assert out["ndPhase"] == "approval"


def test_r3_non_queued_states_clear_queue_position() -> None:
    out = run_web_module(
        f"import {{ FeedView }} from '{STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyEvent({ kind: 'task_started', task_id: 'd1', specialist: 'coder', payload: {\n"
        "  kind: 'dispatch', status: 'queued', sender_specialist: 'main',\n"
        "  dispatch: { goal: 'fix', mode: 'async' },\n"
        "} });\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'd1', specialist: 'coder',\n"
        "  payload: { state: 'queued', queue_position: 3, mode: 'async' } });\n"
        "const qProg = feed.taskProgress.get('d1').queuePosition;\n"
        "const qCard = feed.turns.get('d1').dispatchCard.state.queuePosition;\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'd1', specialist: 'coder',\n"
        "  payload: { state: 'running' } });\n"
        "const rProg = feed.taskProgress.get('d1').queuePosition;\n"
        "const rCard = feed.turns.get('d1').dispatchCard.state.queuePosition;\n"
        "feed.applyEvent({ kind: 'need_decision', task_id: 'd1', specialist: 'coder',\n"
        "  payload: { approval_id: 'a1', text: 'ok?' } });\n"
        "const wProg = feed.taskProgress.get('d1').queuePosition;\n"
        "const wCard = feed.turns.get('d1').dispatchCard.state.queuePosition;\n"
        "feed.applyEvent({ kind: 'final', task_id: 'd1', specialist: 'coder',\n"
        "  payload: { text: 'done' } });\n"
        "const tProg = feed.taskProgress.get('d1')?.queuePosition || 0;\n"
        "const tCard = feed.turns.get('d1').dispatchCard.state.queuePosition;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  qProg, qCard, rProg, rCard, wProg, wCard, tProg, tCard,\n"
        "}));"
    )
    assert out["qProg"] == 3
    assert out["qCard"] == 3
    assert out["rProg"] == 0
    assert out["rCard"] == 0
    assert out["wProg"] == 0
    assert out["wCard"] == 0
    assert out["tProg"] == 0
    assert out["tCard"] == 0


def test_r4_projected_dispatch_events_never_follow_scroller() -> None:
    out = run_web_module(
        f"import {{ FeedView }} from '{STATIC}turns.js';\n"
        "const rafs = mockAnimationFrames();\n"
        "const flush = () => { for (const fn of [...rafs.values()]) fn(); rafs.clear(); };\n"
        "const feed = makeFeedView(FeedView, { activeAgent: () => 'main' });\n"
        "let follows = 0;\n"
        "feed.scroller.follow = () => { follows += 1; };\n"
        "feed.applyEvent({ kind: 'task_started', task_id: 'd_bg', session_id: 's_c', specialist: 'coder',\n"
        "  payload: { kind: 'dispatch', status: 'running', sender_specialist: 'main',\n"
        "    dispatch: { goal: 'bg', mode: 'async' } } });\n"
        "flush();\n"
        "const afterStart = follows;\n"
        "for (let i = 0; i < 20; i++) {\n"
        "  feed.applyEvent({ kind: 'text_delta', task_id: 'd_bg', session_id: 's_c', specialist: 'coder',\n"
        "    payload: { delta: 'x' } });\n"
        "  feed.applyEvent({ kind: 'step', task_id: 'd_bg', session_id: 's_c', specialist: 'coder',\n"
        "    payload: { step: i + 1, status: 'running' } });\n"
        "}\n"
        "flush();\n"
        "const afterStream = follows;\n"
        "feed.applyEvent({ kind: 'final', task_id: 'd_bg', session_id: 's_c', specialist: 'coder',\n"
        "  payload: { text: 'done' } });\n"
        "flush();\n"
        "const afterFinal = follows;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  afterStart, afterStream, afterFinal,\n"
        "}));"
    )
    assert out["afterStart"] == 0
    assert out["afterStream"] == 0
    assert out["afterFinal"] == 0


def test_r5_stopwatch_subsecond_ticks_do_not_rewrite_running_ui() -> None:
    out = run_web_module(
        f"import {{ FeedView }} from '{STATIC}turns.js';\n"
        "const rafs = mockAnimationFrames();\n"
        "const flush = () => { for (const fn of [...rafs.values()]) fn(); rafs.clear(); };\n"
        "const labels = [];\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r, l) => labels.push(l),\n"
        "});\n"
        "let now = 1000;\n"
        "feed.clock = () => now;\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'c1', specialist: 'coder',\n"
        "  payload: { state: 'running' } });\n"
        "feed.applyEvent({ kind: 'step', task_id: 'c1', specialist: 'coder',\n"
        "  payload: { step: 1, status: 'running' } });\n"
        "flush();\n"
        "feed.syncRunning();\n"
        "const initialCalls = labels.length;\n"
        "for (let i = 1; i <= 8; i++) {\n"
        "  now = 1000 + i * 100;\n"
        "  feed.tickStopwatch();\n"
        "}\n"
        "const subSecondCalls = labels.length - initialCalls;\n"
        "const subSecondLabel = labels[labels.length - 1];\n"
        "now = 2100;\n"
        "feed.tickStopwatch();\n"
        "const nextSecondCalls = labels.length - initialCalls - subSecondCalls;\n"
        "feed.stopStopwatch();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  initialCalls, subSecondCalls, nextSecondCalls, subSecondLabel,\n"
        "}));"
    )
    assert out["initialCalls"] >= 1
    assert out["subSecondCalls"] == 0
    assert out["nextSecondCalls"] == 1
