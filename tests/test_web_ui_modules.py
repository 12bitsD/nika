"""Behavioral tests driving the bundled Web UI native ES modules in Node."""

from __future__ import annotations

import json
import re

from tests.support import REPO_ROOT
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_markdown_escapes_fenced_code_and_renders_blocks() -> None:
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        "const html = renderMarkdown("
        "'### Title\\n\\n```html\\n</code><img src=x onerror=alert(1)>\\n```\\n- item'"
        ");\n"
        "process.stdout.write(JSON.stringify(html));"
    )
    assert '<h3 id="md-title">Title</h3>' in out
    assert "<img" not in out
    assert "&lt;" in out
    assert out.count("<code>") == 1
    assert "<ul>" in out and "<li>item</li>" in out


def test_feed_view_aggregates_argument_deltas_and_settles_steps() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const states = [];\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r, l) => states.push(r ? 'run' : 'idle'),\n"
        "  onSettled: () => states.push('settled'),\n"
        "});\n"
        "const emit = (kind, payload) => feed.applyEvent({\n"
        "  kind, payload, task_id: 't1', specialist: 'main', seq: 1,\n"
        "});\n"
        "emit('step', { step: 1, status: 'running' });\n"
        "emit('step', { step: 1, channel: 'tool_call', name: 'bash' });\n"
        "for (let i = 0; i < 12; i++) {\n"
        "  emit('step', { step: 1, channel: 'tool_call', name: '' });\n"
        "}\n"
        "emit('step', { step: 2, status: 'running' });\n"
        "const view = feed.turns.get('t1');\n"
        "const runningLabel = view.steps.toggle.textContent;\n"
        "emit('final', { text: 'done **ok**' });\n"
        "view.steps.toggle.onclick();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  runningLabel, finalLabel: view.steps.toggle.textContent,\n"
        "  rows: view.steps.list.children.length,\n"
        "  body: view.body.innerHTML, states,\n"
        "}));"
    )
    assert out["runningLabel"] == "▸ 2 steps · step 2 · running"
    assert out["finalLabel"] == "▸ 2 steps · done"
    assert out["rows"] == 2
    assert "done <strong>ok</strong>" in out["body"]
    assert out["states"][-2:] == ["idle", "settled"]


def test_feed_view_dedupes_steer_and_syncs_approval_state() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const approvals = [];\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onApproval: (a) => approvals.push(a?.id || null),\n"
        "});\n"
        "feed.appendUserMessage('steer me', 't1', { isSteer: true });\n"
        "feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: 't1', specialist: 'main',\n"
        "  payload: { state: 'steered', text: 'steer me' },\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'need_decision', task_id: 't1', specialist: 'main',\n"
        "  payload: { approval_id: 'ap1', text: 'ok?' },\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: 't1', specialist: 'main',\n"
        "  payload: { state: 'decided', source: 'feishu' },\n"
        "});\n"
        "const view = feed.turns.get('t1');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  userLines: view.root.querySelectorAll('.user-line').length,\n"
        "  approvals, finalApproval: feed.approvalId,\n"
        "}));"
    )
    assert out["userLines"] == 1
    assert out["approvals"] == [None, "ap1", None]
    assert out["finalApproval"] == ""


def test_thread_session_discards_stale_history_and_sse_after_switch() -> None:
    out = _run_node(
        f"import {{ ThreadSession }} from '{_STATIC}session.js';\n"
        "const pending = new Map();\n"
        "const sources = [];\n"
        "const fetchImpl = (url, opt) => new Promise((resolve, reject) => {\n"
        "  pending.set(url, { resolve, reject, signal: opt.signal });\n"
        "});\n"
        "const session = new ThreadSession({\n"
        "  fetchImpl,\n"
        "  eventSourceFactory: (url) => {\n"
        "    const s = { url, closed: false, close() { this.closed = true; } };\n"
        "    sources.push(s);\n"
        "    return s;\n"
        "  },\n"
        "});\n"
        "const seen = [];\n"
        "const handlers = (tag) => ({\n"
        "  onHistory: () => seen.push(tag + ':hist'),\n"
        "  onEvent: (ev) => seen.push(tag + ':' + ev.payload.delta),\n"
        "  onConnState: () => {}, onError: (m) => seen.push(tag + ':err'),\n"
        "});\n"
        "const p1 = session.open('web:a', handlers('a'));\n"
        "const keyA = [...pending.keys()].find((k) => k.includes('web%3Aa'));\n"
        "pending.get(keyA).resolve({\n"
        "  ok: true, json: async () => ({ turns: [], events: [] }),\n"
        "});\n"
        "await p1;\n"
        "const p2 = session.open('web:b', handlers('b'));\n"
        "const keyB = [...pending.keys()].find((k) => k.includes('web%3Ab'));\n"
        "const p3 = session.open('web:c', handlers('c'));\n"
        "const keyC = [...pending.keys()].find((k) => k.includes('web%3Ac'));\n"
        "const staleMsg = JSON.stringify({ seq: 9, payload: { delta: 'x' } });\n"
        "sources[0].onmessage({ data: staleMsg });\n"
        "pending.get(keyB).resolve({ ok: true, json: async () => ({}) });\n"
        "pending.get(keyC).resolve({\n"
        "  ok: true, json: async () => ({ turns: [], events: [] }),\n"
        "});\n"
        "await Promise.all([p2, p3]);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  seen, abortedB: pending.get(keyB).signal.aborted,\n"
        "  closedA: sources[0].closed, sources: sources.length,\n"
        "}));"
    )
    assert out["abortedB"] is True
    assert out["closedA"] is True
    assert out["seen"] == ["a:hist", "c:hist"]
    assert out["sources"] == 2


def test_composer_keeps_draft_and_attachments_on_send_failure() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const notes = [];\n"
        "const sent = [];\n"
        "let fail = true;\n"
        "const composer = makeComposer(ComposerController, {\n"
        "  api: async () => fail\n"
        "    ? { ok: false, status: 500 }\n"
        "    : { ok: true, json: async () => ({ ok: true, task_id: 't9' }) },\n"
        "  currentThread: () => 'web:t',\n"
        "  notify: (m) => notes.push(m),\n"
        "  onSent: (label, steered, id) => sent.push({ label, steered, id }),\n"
        "});\n"
        "composer.pendingByThread.set('web:t', [\n"
        "  { attachment_id: 'a1', filename: 'f.txt' },\n"
        "]);\n"
        "composer.input.value = 'draft text';\n"
        "await composer.submit('web:t', () => true);\n"
        "const afterFail = {\n"
        "  value: composer.input.value,\n"
        "  atts: composer.attachmentsFor('web:t').length,\n"
        "};\n"
        "fail = false;\n"
        "await composer.submit('web:t', () => true);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  afterFail, notes, sent,\n"
        "  finalValue: composer.input.value,\n"
        "  finalAtts: composer.attachmentsFor('web:t').length,\n"
        "}));"
    )
    assert out["afterFail"] == {"value": "draft text", "atts": 1}
    assert len(out["notes"]) == 1
    assert "500" in out["notes"][0]
    expected_sent = [{"label": "draft text", "steered": False, "id": "t9"}]
    assert out["sent"] == expected_sent
    assert out["finalValue"] == ""
    assert out["finalAtts"] == 0


def test_navigator_and_shared_option_renderers() -> None:
    out = _run_node(
        f"import {{ renderAgentOptions, renderSourceTabs }} from '{_STATIC}sidebar.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        "renderAgentOptions(fakeDoc);\n"
        "renderSourceTabs(fakeDoc);\n"
        "const calls = [];\n"
        "let handlers = null;\n"
        "const model = {\n"
        "  threads: [], byKey: new Map(), sourceFilter: '', curThread: '',\n"
        "  titleFor: () => 'x',\n"
        "  select(tk) { this.curThread = tk; },\n"
        "};\n"
        "const nav = new ThreadNavigator('web:a', {\n"
        "  doc: fakeDoc, model,\n"
        "  sidebar: { renderContainer: () => {} },\n"
        "  feed: {\n"
        "    approvalId: '', activeTasks: new Set(), turns: new Map(),\n"
        "    reset: () => calls.push('feed.reset'),\n"
        "    applyHistory: () => calls.push('feed.history'),\n"
        "    applyEvent: () => calls.push('feed.ev'),\n"
        "  },\n"
        "  session: {\n"
        "    open: (tk, h) => { handlers = h; calls.push('open:' + tk); },\n"
        "    noteSeq: () => {},\n"
        "  },\n"
        "  composer: { activateThread: (tk) => calls.push('atts:' + tk) },\n"
        "  palette: { isOpen: () => false, close: () => {} },\n"
        "  api: async () => ({ ok: true, json: async () => ({}) }),\n"
        "  setMobilePage: () => {},\n"
        "});\n"
        "globalThis.history = { replaceState: () => {} };\n"
        "nav.open('web:x');\n"
        "handlers.onHistory({ turns: [], events: [{ seq: 1 }] });\n"
        "handlers.onEvent({ seq: 2 });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  specCount: fakeDoc.getElementById('specSel').children.length,\n"
        "  mSpecCount: fakeDoc.getElementById('mSpecSel').children.length,\n"
        "  srcCount: fakeDoc.getElementById('sourceTabs').children.length,\n"
        "  cur: nav.curThread, modelCur: model.curThread, calls,\n"
        "}));"
    )
    assert out["specCount"] == 5 and out["mSpecCount"] == 5
    assert out["srcCount"] == 3
    assert out["cur"] == "web:x" and out["modelCur"] == "web:x"
    assert "open:web:x" in out["calls"]
    assert "feed.history" in out["calls"]
    assert "feed.ev" in out["calls"]


def test_composer_locks_in_flight_submit_and_ignores_ime_enter() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        f"import {{ bindComposerEvents }} from '{_STATIC}bindings.js';\n"
        "let calls = 0;\n"
        "let release = null;\n"
        "const gate = new Promise((r) => { release = r; });\n"
        "const composer = makeComposer(ComposerController, {\n"
        "  api: async () => {\n"
        "    calls++;\n"
        "    await gate;\n"
        "    return {\n"
        "      ok: true, json: async () => ({ ok: true, task_id: 't1' }),\n"
        "    };\n"
        "  },\n"
        "  currentThread: () => 'web:t',\n"
        "});\n"
        "composer.input.value = 'hello';\n"
        "const p1 = composer.submit('web:t', () => true);\n"
        "const p2 = composer.submit('web:t', () => true);\n"
        "release();\n"
        "await Promise.all([p1, p2]);\n"
        "let submitted = 0;\n"
        "const form = fakeDoc.getElementById('composeForm');\n"
        "form.requestSubmit = () => { submitted++; };\n"
        "bindComposerEvents(fakeDoc, composer,\n"
        "  { handleSlashKey: () => false },\n"
        "  { currentThread: () => 'web:t', generation: () => 1 });\n"
        "composer.input.listeners.keydown({\n"
        "  key: 'Enter', shiftKey: false, isComposing: false, keyCode: 229,\n"
        "  preventDefault: () => {},\n"
        "});\n"
        "process.stdout.write(JSON.stringify({ calls, submitted }));"
    )
    assert out["calls"] == 1
    assert out["submitted"] == 0


def test_server_search_not_dropped_and_stop_clears_running_ui() -> None:
    out = _run_node(
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const model = new ThreadListModel();\n"
        "model.setThreads([\n"
        "  { thread_key: 'web:a', title: '看下今天日程', source: 'web',\n"
        "    active_task_id: 'a', last_specialist: 'main' },\n"
        "], '架构复盘');\n"
        "const matched = model.filtered('架构复盘').map((t) => t.thread_key);\n"
        "let settled = 0;\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onSettled: () => { settled++; },\n"
        "});\n"
        "feed.applyEvent({ kind: 'step', task_id: 'a', payload: { step: 1 } });\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'a',\n"
        "  payload: { state: 'stopped', source: 'web' } });\n"
        "feed.applyEvent({ kind: 'error', task_id: 'b',\n"
        "  payload: { error: 'boom' } });\n"
        "const nav = new ThreadNavigator('web:a', {\n"
        "  doc: fakeDoc, model,\n"
        "  sidebar: { renderContainer: () => {} }, feed,\n"
        "  session: { open: () => {} }, composer: { activateThread: () => {} },\n"
        "  palette: { isOpen: () => false }, api: async () => ({}),\n"
        "  setMobilePage: () => {},\n"
        "});\n"
        "nav.syncTitlebar();\n"
        "const stopHidden = fakeDoc.getElementById('stopBtn')\n"
        "  .classList.contains('hidden');\n"
        "process.stdout.write(JSON.stringify({ matched, settled, stopHidden }));"
    )
    assert out["matched"] == ["web:a"]
    assert out["settled"] >= 2
    assert out["stopHidden"] is True


def test_refresh_keeps_search_and_steer_dedupes_across_tasks() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        "const urls = [];\n"
        "fakeDoc.getElementById('sideSearch').value = '架构复盘';\n"
        "const model = {\n"
        "  threads: [], byKey: new Map(), sourceFilter: '', showArchived: false,\n"
        "  select() {}, setThreads() {}, titleFor: () => 'x',\n"
        "};\n"
        "const nav = new ThreadNavigator('web:a', {\n"
        "  doc: fakeDoc, model,\n"
        "  sidebar: { renderContainer: () => {} },\n"
        "  feed: { approvalId: '', activeTasks: new Set() },\n"
        "  session: { open: () => {} }, composer: { activateThread: () => {} },\n"
        "  palette: { isOpen: () => false },\n"
        "  api: async (url) => {\n"
        "    urls.push(url);\n"
        "    return { ok: true, json: async () => ({ threads: [] }) };\n"
        "  },\n"
        "  setMobilePage: () => {},\n"
        "});\n"
        "await nav.refresh();\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.appendUserMessage('parent task', 'parent1', { isSteer: false });\n"
        "feed.applyEvent({ kind: 'step', task_id: 'parent1', payload: { step: 1 } });\n"
        "feed.applyEvent({ kind: 'step', task_id: 'child1', payload: { step: 1 } });\n"
        "feed.appendUserMessage('补充一下约束', feed.lastTaskId, { isSteer: true });\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'parent1',\n"
        "  payload: { state: 'steered', text: '补充一下约束' } });\n"
        "const parentLines = feed.turns.get('parent1')\n"
        "  .root.querySelectorAll('.user-line').length;\n"
        "const childLines = feed.turns.get('child1')\n"
        "  .root.querySelectorAll('.user-line').length;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  lastUrl: urls[urls.length - 1], parentLines, childLines,\n"
        "}));"
    )
    assert "q=%E6%9E%B6%E6%9E%84%E5%A4%8D%E7%9B%98" in out["lastUrl"]
    assert out["parentLines"] == 2
    assert out["childLines"] == 0


def test_queued_thread_keeps_stop_and_same_steer_allowed_next_turn() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "const model = {\n"
        "  byKey: new Map([['web:q', {\n"
        "    thread_key: 'web:q', active_task_id: 'q1', last_specialist: 'main',\n"
        "  }]]),\n"
        "  sourceFilter: '', showArchived: false,\n"
        "  select() {}, titleFor: () => 'q',\n"
        "};\n"
        "const nav = new ThreadNavigator('web:q', {\n"
        "  doc: fakeDoc, model, feed,\n"
        "  sidebar: { renderContainer: () => {} },\n"
        "  session: { open: () => {} }, composer: { activateThread: () => {} },\n"
        "  palette: { isOpen: () => false }, api: async () => ({}),\n"
        "  setMobilePage: () => {},\n"
        "});\n"
        "nav.syncTitlebar();\n"
        "const queuedStopVisible = !fakeDoc.getElementById('stopBtn')\n"
        "  .classList.contains('hidden');\n"
        "feed.applyEvent({ kind: 'step', task_id: 'a', payload: { step: 1 } });\n"
        "feed.appendUserMessage('继续', 'a', { isSteer: true });\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'a',\n"
        "  payload: { state: 'steered', text: '继续' } });\n"
        "feed.applyEvent({ kind: 'final', task_id: 'a', payload: { text: 'ok' } });\n"
        "feed.appendUserMessage('next task', 'b', { isSteer: false });\n"
        "feed.applyEvent({ kind: 'step', task_id: 'b', payload: { step: 1 } });\n"
        "feed.appendUserMessage('继续', 'b', { isSteer: true });\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'b',\n"
        "  payload: { state: 'steered', text: '继续' } });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  queuedStopVisible,\n"
        "  aLines: feed.turns.get('a').root.querySelectorAll('.user-line').length,\n"
        "  bLines: feed.turns.get('b').root.querySelectorAll('.user-line').length,\n"
        "}));"
    )
    assert out["queuedStopVisible"] is True
    assert out["aLines"] == 1
    assert out["bLines"] == 2


def test_repeated_identical_steer_renders_live_and_on_replay() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const sync = (f, seq) => f.applyEvent({\n"
        "  kind: 'state_sync', task_id: 'a', seq,\n"
        "  payload: { state: 'steered', text: '继续' },\n"
        "});\n"
        "const live = makeFeedView(FeedView);\n"
        "live.appendUserMessage('p', 'a');\n"
        "live.applyEvent({ kind: 'step', task_id: 'a', seq: 1, payload: {} });\n"
        "live.appendUserMessage('继续', 'a', { isSteer: true });\n"
        "sync(live, 2);\n"
        "live.appendUserMessage('继续', 'a', { isSteer: true });\n"
        "sync(live, 3);\n"
        "const replay = makeFeedView(FeedView);\n"
        "replay.loadTurns([{ task_id: 'a', prompt: 'p', status: 'done' }]);\n"
        "sync(replay, 2);\n"
        "sync(replay, 3);\n"
        "replay.finishHistory();\n"
        "const count = (f) => f.turns.get('a')\n"
        "  .root.querySelectorAll('.user-line').length;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  liveLines: count(live), replayLines: count(replay),\n"
        "}));"
    )
    assert out["liveLines"] == 3
    assert out["replayLines"] == 3


def test_refresh_discards_stale_out_of_order_responses() -> None:
    out = _run_node(
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        "const pending = [];\n"
        "const model = new ThreadListModel();\n"
        "const nav = new ThreadNavigator('web:a', {\n"
        "  doc: fakeDoc, model,\n"
        "  sidebar: { renderContainer: () => {} },\n"
        "  feed: { approvalId: '', activeTasks: new Set(), turns: new Map() },\n"
        "  session: { open: () => {} }, composer: { activateThread: () => {} },\n"
        "  palette: { isOpen: () => false },\n"
        "  api: (url) => new Promise((resolve) => {\n"
        "    pending.push({ url, resolve });\n"
        "  }),\n"
        "  setMobilePage: () => {},\n"
        "});\n"
        "const p1 = nav.refresh('a');\n"
        "const p2 = nav.refresh('ab');\n"
        "const reply = (i, key) => pending[i].resolve({\n"
        "  ok: true, json: async () => ({ threads: [{ thread_key: key }] }),\n"
        "});\n"
        "reply(1, 'web:ab_hit');\n"
        "await p2;\n"
        "reply(0, 'web:a_hit');\n"
        "await p1;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  keys: model.threads.map((t) => t.thread_key),\n"
        "  serverQuery: model.serverQuery,\n"
        "}));"
    )
    assert out["keys"] == ["web:ab_hit"]
    assert out["serverQuery"] == "ab"


def test_palette_close_restores_focus_and_ignores_ime_keys() -> None:
    out = _run_node(
        f"import {{ CommandPalette }} from '{_STATIC}palette.js';\n"
        "let focused = 0;\n"
        "let ran = 0;\n"
        "const pEls = makePaletteEls();\n"
        "pEls.overlay.classList.add('hidden');\n"
        "const palette = new CommandPalette(fakeDoc, pEls, {\n"
        "  commands: () => [{ label: 'run', hint: '', run: () => { ran++; } }],\n"
        "  starterItems: () => [], sessionItems: () => [],\n"
        "  refreshThreads: () => {}, focusComposer: () => { focused++; },\n"
        "});\n"
        "palette.close();\n"
        "const closedFocus = focused;\n"
        "palette.open('root');\n"
        "palette.close();\n"
        "const toggleFocus = focused;\n"
        "palette.open('root');\n"
        "palette.handleKey({\n"
        "  key: 'Enter', isComposing: true, keyCode: 229,\n"
        "  preventDefault: () => {},\n"
        "});\n"
        "process.stdout.write(JSON.stringify({ closedFocus, toggleFocus, ran }));"
    )
    assert out["closedFocus"] == 0
    assert out["toggleFocus"] == 1
    assert out["ran"] == 0


def test_steer_uses_server_task_label_and_keeps_turn_specialist() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ createComposerHooks }} from '{_STATIC}wiring.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.appendUserMessage('parent', 'a', { specialist: 'main' });\n"
        "feed.applyEvent({ kind: 'step', task_id: 'a', payload: { step: 1 } });\n"
        "feed.applyEvent({\n"
        "  kind: 'step', task_id: 'b', specialist: 'coder', payload: { step: 1 },\n"
        "});\n"
        "const app = {\n"
        "  feed, nav: { curThread: 'web:t' },\n"
        "  composer: { specialist: 'coder', workspace: '' },\n"
        "  setMobilePage: () => {}, applyTheme: () => {}, slashDefs: [],\n"
        "  palette: { close: () => {}, updateSlash: () => {} },\n"
        "};\n"
        "const composer = new ComposerController(fakeDoc, createComposerHooks(app));\n"
        "app.composer = composer;\n"
        "composer.input.value = '';\n"
        "composer.afterSend({\n"
        "  threadKey: 'web:t', isCurrent: () => true, text: '', atts: [],\n"
        "  data: { steered: true, task_id: 'b', text: '[附件: a.png]' },\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: 'b',\n"
        "  payload: { state: 'steered', text: '[附件: a.png]' },\n"
        "});\n"
        "const lines = (id) => feed.turns.get(id)\n"
        "  .root.querySelectorAll('.user-line')\n"
        "  .map((el) => el.children[1].textContent);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  aLines: lines('a'), bLines: lines('b'), aSpec: feed.turns.get('a').spec,\n"
        "}));"
    )
    assert out["aLines"] == ["parent"]
    assert out["bLines"] == ["[附件: a.png]"]
    assert out["aSpec"] == "main"


def test_steer_with_attachments_renders_once_in_both_race_orders() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ createComposerHooks }} from '{_STATIC}wiring.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.appendUserMessage('parent', 't1', { specialist: 'main' });\n"
        "const app = {\n"
        "  feed, nav: { curThread: 'web:t' },\n"
        "  composer: { specialist: 'main', workspace: '' },\n"
        "  setMobilePage: () => {}, applyTheme: () => {}, slashDefs: [],\n"
        "  palette: { close: () => {}, updateSlash: () => {} },\n"
        "};\n"
        "const composer = new ComposerController(fakeDoc, createComposerHooks(app));\n"
        "app.composer = composer;\n"
        "composer.input.value = '';\n"
        "const rawText = '碰到了个前端的bug顺手提多个PR修了吧';\n"
        "const serverPrompt = rawText + '\\n\\n[Attachments]\\n- image:att_1 (image.png, image/png, path=web_t/att_1_image.png)';\n"
        "const atts = [{ attachment_id: 'att_1', filename: 'image.png' }];\n"
        "const data = { steered: true, task_id: 't1', text: serverPrompt };\n"
        "const syncEv = {\n"
        "  kind: 'state_sync', task_id: 't1', specialist: 'main',\n"
        "  payload: { state: 'steered', text: serverPrompt },\n"
        "};\n"
        "const send = () => composer.afterSend({\n"
        "  threadKey: 'web:t', isCurrent: () => true, text: rawText, atts, data,\n"
        "});\n"
        "// Order 1: SSE steer sync arrives before HTTP POST resolves\n"
        "feed.applyEvent(syncEv);\n"
        "send();\n"
        "const afterSseFirst = feed.turns.get('t1')\n"
        "  .root.querySelectorAll('.user-line').length;\n"
        "// Order 2: fresh turn where HTTP POST resolves before SSE steer sync\n"
        "feed.appendUserMessage('parent2', 't2', { specialist: 'main' });\n"
        "data.task_id = 't2'; syncEv.task_id = 't2';\n"
        "send();\n"
        "feed.applyEvent(syncEv);\n"
        "const afterHttpFirst = feed.turns.get('t2')\n"
        "  .root.querySelectorAll('.user-line').length;\n"
        "const rendered = feed.turns.get('t2').root.querySelectorAll('.user-line')\n"
        "  .map((el) => el.children[1].textContent);\n"
        "process.stdout.write(JSON.stringify({ afterSseFirst, afterHttpFirst, rendered }));"
    )
    assert out["afterSseFirst"] == 2  # parent + single deduped steer line
    assert out["afterHttpFirst"] == 2
    assert out["rendered"][1].startswith("碰到了个前端的bug顺手提多个PR修了吧")
    assert "[Attachments]" in out["rendered"][1]


def test_duplicate_send_response_does_not_add_a_ghost_turn() -> None:
    """R27-1: a retried send (same client_request_id) that the server already
    ingested answers `{duplicate:true, steered:false}`. The client must not
    append a second user line or open a fresh turn for it."""
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ createComposerHooks }} from '{_STATIC}wiring.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.appendUserMessage('parent', 't1', { specialist: 'main' });\n"
        "const app = {\n"
        "  doc: fakeDoc, feed, nav: { curThread: 'web:t' },\n"
        "  composer: { specialist: 'main', workspace: '' },\n"
        "  setMobilePage: () => {}, applyTheme: () => {}, slashDefs: [],\n"
        "  palette: { close: () => {}, updateSlash: () => {} },\n"
        "};\n"
        "const composer = new ComposerController(fakeDoc, createComposerHooks(app));\n"
        "app.composer = composer;\n"
        "composer.afterSend({\n"
        "  threadKey: 'web:t', isCurrent: () => true,\n"
        "  text: '继续', atts: [],\n"
        "  data: { ok: true, duplicate: true, steered: false,\n"
        "    task_id: 't_ghost', text: '继续' },\n"
        "});\n"
        "const view = feed.turns.get('t1');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  turns: [...feed.turns.keys()],\n"
        "  lines: view.root.querySelectorAll('.user-line').length,\n"
        "}));"
    )
    assert out["turns"] == ["t1"], out
    assert out["lines"] == 1, out


def test_duplicate_steer_reply_clears_pending_id_and_refreshes_queue() -> None:
    """R28-2: a duplicate reply carries steered=false, so the client must take
    the intent from the request mode: a queued duplicate refreshes the queue
    bar, and the retried request id leaves the pending set so its later echo
    does not write a -1 steer balance (which would swallow the next local
    steer of the same text)."""
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ createComposerHooks }} from '{_STATIC}wiring.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.appendUserMessage('parent', 't1', { specialist: 'main' });\n"
        "let queueRefreshes = 0;\n"
        "const app = {\n"
        "  doc: fakeDoc, feed, nav: { curThread: 'web:t' },\n"
        "  composer: { specialist: 'main', workspace: '' },\n"
        "  queueBar: { refresh() { queueRefreshes += 1; } },\n"
        "  setMobilePage: () => {}, applyTheme: () => {}, slashDefs: [],\n"
        "  palette: { close: () => {}, updateSlash: () => {} },\n"
        "};\n"
        "const composer = new ComposerController(fakeDoc, createComposerHooks(app));\n"
        "app.composer = composer;\n"
        "feed.noteLocalSend('req-q');\n"
        "composer.afterSend({\n"
        "  threadKey: 'web:t', isCurrent: () => true, text: '继续', atts: [],\n"
        "  sendMode: 'steer', clientRequestId: 'req-q',\n"
        "  data: { ok: true, duplicate: true, steered: false,\n"
        "    task_id: 't1', text: '继续' },\n"
        "});\n"
        "const pendingAfter = feed.pendingLocalSends.size;\n"
        "feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: 't1', seq: 5,\n"
        "  payload: { state: 'steered', text: '继续',\n"
        "    origin_event_id: 'web:web:t:req-q' },\n"
        "});\n"
        "const view = feed.turns.get('t1');\n"
        "const balanceAfterEcho = view.steerBalance.get('继续') || 0;\n"
        "feed.appendUserMessage('继续', 't1', { isSteer: true });\n"
        "const steers = view.userInputs.filter((i) => i.isSteer).length;\n"
        "feed.noteLocalSend('req-q2');\n"
        "composer.afterSend({\n"
        "  threadKey: 'web:t', isCurrent: () => true, text: '排队一条', atts: [],\n"
        "  sendMode: 'queue', clientRequestId: 'req-q2',\n"
        "  data: { ok: true, duplicate: true, steered: false,\n"
        "    queued: false, task_id: 't1', text: '排队一条' },\n"
        "});\n"
        "process.stdout.write(JSON.stringify({\n"
        "  pendingAfter,\n"
        "  balanceAfterEcho,\n"
        "  steers,\n"
        "  queueRefreshes,\n"
        "}));"
    )
    assert out["pendingAfter"] == 0, out
    assert out["balanceAfterEcho"] == 0, out
    assert out["steers"] == 2, out
    assert out["queueRefreshes"] == 1, out


def test_attachment_echo_consistent_across_modes_races_and_history() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ createComposerHooks }} from '{_STATIC}wiring.js';\n"
        "const results = {};\n"
        "const secret = 'ghp_' + 'a1B2'.repeat(6);\n"
        "const rawText = 'use token ' + secret + ' now';\n"
        "const redacted = 'use token [REDACTED] now'\n"
        "  + '\\n\\n[Attachments]\\n- image:att_1 (a.png, image/png, '\n"
        "  + 'path=web_t/att_1_a.png)';\n"
        "const atts = [{ attachment_id: 'att_1', filename: 'a.png' }];\n"
        "for (const mode of ['auto', 'queue', 'steer']) {\n"
        "  for (const order of ['httpFirst', 'sseFirst']) {\n"
        "    const feed = makeFeedView(FeedView);\n"
        "    const app = {\n"
        "      feed, nav: { curThread: 'web:t' },\n"
        "      composer: { specialist: 'main', workspace: '' },\n"
        "      setMobilePage: () => {}, applyTheme: () => {}, slashDefs: [],\n"
        "      palette: { close: () => {}, updateSlash: () => {} },\n"
        "    };\n"
        "    const composer = new ComposerController(\n"
        "      fakeDoc, createComposerHooks(app),\n"
        "    );\n"
        "    app.composer = composer;\n"
        "    feed.appendUserMessage('parent', 't1', { specialist: 'main' });\n"
        "    const steered = mode === 'steer';\n"
        "    const tid = steered ? 't1' : 'q1';\n"
        "    const data = {\n"
        "      steered, queued: !steered, task_id: tid, text: redacted,\n"
        "    };\n"
        "    const ev = steered\n"
        "      ? { kind: 'state_sync', task_id: tid, specialist: 'main',\n"
        "          payload: { state: 'steered', text: redacted } }\n"
        "      : { kind: 'task_started', task_id: tid, specialist: 'main',\n"
        "          payload: {\n"
        "            kind: 'ingress', prompt: redacted, status: 'queued',\n"
        "          } };\n"
        "    const send = () => composer.afterSend({\n"
        "      threadKey: 'web:t', isCurrent: () => true,\n"
        "      text: rawText, atts,\n"
        "      data, sendMode: mode,\n"
        "    });\n"
        "    if (order === 'sseFirst') { feed.applyEvent(ev); send(); }\n"
        "    else { send(); feed.applyEvent(ev); }\n"
        "    const liveLines = feed.turns.get(tid).userInputs\n"
        "      .map((u) => u.text);\n"
        "    feed.reset();\n"
        "    if (steered) {\n"
        "      feed.applyHistory(\n"
        "        [{ task_id: 't1', kind: 'ingress', prompt: 'parent',\n"
        "           specialist: 'main', status: 'running' }],\n"
        "        [{ ...ev, seq: 2 }],\n"
        "      );\n"
        "    } else {\n"
        "      feed.applyHistory(\n"
        "        [{ task_id: 'q1', kind: 'ingress', prompt: redacted,\n"
        "           specialist: 'main', status: 'queued' }],\n"
        "        [],\n"
        "      );\n"
        "    }\n"
        "    const histLines = feed.turns.get(tid).userInputs\n"
        "      .map((u) => u.text);\n"
        "    results[mode + '_' + order] = { liveLines, histLines };\n"
        "  }\n"
        "}\n"
        "process.stdout.write(JSON.stringify(results));"
    )
    for mode in ("auto", "queue", "steer"):
        for order in ("httpFirst", "sseFirst"):
            entry = out[f"{mode}_{order}"]
            live = entry["liveLines"]
            hist = entry["histLines"]
            assert len(live) == (2 if mode == "steer" else 1)
            assert live[-1] == hist[-1]
            assert "[Attachments]" in live[-1]
            assert "[REDACTED]" in live[-1]
            assert "ghp_" not in live[-1]


def test_retired_queue_task_ignores_late_started_and_nonterminal_sync() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "const res = {};\n"
        "for (const op of ['deleted', 'steered']) {\n"
        "  const qid = 'q_' + op;\n"
        "  feed.applyEvent({\n"
        "    kind: 'state_sync', task_id: '', specialist: 'main',\n"
        "    payload: { state: 'queue_updated', op, task_id: qid },\n"
        "  });\n"
        "  feed.applyEvent({\n"
        "    kind: 'task_started', task_id: qid, specialist: 'main',\n"
        "    payload: { kind: 'ingress', prompt: 'ghost', status: 'queued' },\n"
        "  });\n"
        "  const sysBefore = feed.sysLines.length;\n"
        "  feed.applyEvent({\n"
        "    kind: 'state_sync', task_id: qid, specialist: 'main',\n"
        "    payload: { state: 'queued', queue_position: 2 },\n"
        "  });\n"
        "  feed.applyEvent({\n"
        "    kind: 'state_sync', task_id: qid, specialist: 'main',\n"
        "    payload: { state: 'running' },\n"
        "  });\n"
        "  feed.applyEvent({\n"
        "    kind: 'step', task_id: qid, specialist: 'main',\n"
        "    payload: { step: 1, channel: 'tool_call', name: 'bash', status: 'done' },\n"
        "  });\n"
        "  feed.applyEvent({\n"
        "    kind: 'final', task_id: qid, specialist: 'main',\n"
        "    payload: { text: 'late final' },\n"
        "  });\n"
        "  feed.applyEvent({\n"
        "    kind: 'state_sync', task_id: qid, specialist: 'main',\n"
        "    payload: { state: 'stopped' },\n"
        "  });\n"
        "  res[op] = {\n"
        "    hasTurn: feed.turns.has(qid),\n"
        "    active: feed.activeTasks.has(qid),\n"
        "    sysAdded: feed.sysLines.length - sysBefore,\n"
        "  };\n"
        "}\n"
        "feed.reset();\n"
        "feed.applyEvent({\n"
        "  kind: 'task_started', task_id: 'q_deleted', specialist: 'main',\n"
        "  payload: { kind: 'ingress', prompt: 'fresh', status: 'queued' },\n"
        "});\n"
        "res.afterReset = feed.turns.has('q_deleted');\n"
        "process.stdout.write(JSON.stringify(res));"
    )
    for op in ("deleted", "steered"):
        assert out[op]["hasTurn"] is False
        assert out[op]["active"] is False
        assert out[op]["sysAdded"] == 0
    assert out["afterReset"] is True


def test_history_replay_steer_does_not_pollute_steer_balance() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ createComposerHooks }} from '{_STATIC}wiring.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "const app = {\n"
        "  feed, nav: { curThread: 'web:t' },\n"
        "  composer: { specialist: 'main', workspace: '' },\n"
        "  setMobilePage: () => {}, applyTheme: () => {}, slashDefs: [],\n"
        "  palette: { close: () => {}, updateSlash: () => {} },\n"
        "};\n"
        "const composer = new ComposerController(\n"
        "  fakeDoc, createComposerHooks(app),\n"
        ");\n"
        "app.composer = composer;\n"
        "feed.applyHistory(\n"
        "  [{ task_id: 't1', kind: 'ingress', prompt: 'parent',\n"
        "     specialist: 'main', status: 'running' }],\n"
        "  [{ kind: 'state_sync', seq: 2, task_id: 't1', specialist: 'main',\n"
        "     payload: { state: 'steered', text: 'same steer' } }],\n"
        ");\n"
        "const view = feed.turns.get('t1');\n"
        "const steerCount = () => view.userInputs\n"
        "  .filter((u) => u.isSteer).length;\n"
        "const replaySteers = steerCount();\n"
        "const balanceSizeAfterReplay = view.steerBalance.size;\n"
        "composer.afterSend({\n"
        "  threadKey: 'web:t', isCurrent: () => true,\n"
        "  text: 'same steer', atts: [],\n"
        "  data: { steered: true, task_id: 't1', text: 'same steer' },\n"
        "});\n"
        "const optimisticSteers = steerCount();\n"
        "feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: 't1', specialist: 'main',\n"
        "  payload: { state: 'steered', text: 'same steer' },\n"
        "});\n"
        "const finalSteers = steerCount();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  replaySteers, balanceSizeAfterReplay,\n"
        "  optimisticSteers, finalSteers,\n"
        "}));"
    )
    assert out["replaySteers"] == 1
    assert out["balanceSizeAfterReplay"] == 0
    assert out["optimisticSteers"] == 2
    assert out["finalSteers"] == 2


def test_step_rows_skip_unchanged_innerhtml_writes() -> None:
    out = _run_node(
        f"import {{ TurnView }} from '{_STATIC}turn_view.js';\n"
        "const view = new TurnView(fakeDoc, 'a', 'main');\n"
        "view.steps.list.classList.remove('hidden');\n"
        "view.recordStep({ step: 1, status: 'running' });\n"
        "const row1 = view.steps.byNum.get(1).row;\n"
        "let writes = 0;\n"
        "let html = row1.innerHTML;\n"
        "Object.defineProperty(row1, 'innerHTML', {\n"
        "  get: () => html,\n"
        "  set: (v) => { writes++; html = v; },\n"
        "});\n"
        "view.recordStep({ step: 1, status: 'running' });\n"
        "const sameStepWrites = writes;\n"
        "view.recordStep({ step: 2, status: 'running' });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  sameStepWrites, afterNewStepWrites: writes,\n"
        "}));"
    )
    assert out["sameStepWrites"] == 0
    assert out["afterNewStepWrites"] == 1


def test_palette_refresh_keeps_sidebar_search_results_intact() -> None:
    out = _run_node(
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ createPaletteActions }} from '{_STATIC}wiring.js';\n"
        "const model = new ThreadListModel();\n"
        "const palette = { isOpen: () => false, close: () => {}, render: () => {} };\n"
        "const api = async (url) => ({\n"
        "  ok: true,\n"
        "  json: async () => ({\n"
        "    threads: url.includes('q=')\n"
        "      ? [{ thread_key: 'web:old', title: '今天吃什么', source: 'web' }]\n"
        "      : [{ thread_key: 'web:new', title: '新会话', source: 'web' }],\n"
        "  }),\n"
        "});\n"
        "const app = {\n"
        "  model, palette, curTheme: 'amber',\n"
        "  composer: { specialist: 'main', workspace: '' },\n"
        "};\n"
        "app.nav = new ThreadNavigator('web:old', {\n"
        "  doc: fakeDoc, model, palette, api,\n"
        "  sidebar: { renderContainer: () => {} },\n"
        "  feed: { approvalId: '', activeTasks: new Set(), turns: new Map() },\n"
        "  session: { open: () => {} }, composer: { activateThread: () => {} },\n"
        "  setMobilePage: () => {},\n"
        "});\n"
        "await app.nav.refresh('架构复盘');\n"
        "await createPaletteActions(app).refreshThreads();\n"
        "const paletteKeys = createPaletteActions(app).sessionItems()\n"
        "  .map((it) => it.label);\n"
        "await app.nav.refreshPalette('架构复盘');\n"
        f"const {{ CommandPalette }} = await import('{_STATIC}palette.js');\n"
        "const pEls = makePaletteEls();\n"
        "const cp = new CommandPalette(fakeDoc, pEls, createPaletteActions(app));\n"
        "cp.mode = 'sessions';\n"
        "cp.els.input.value = '架构复盘';\n"
        "const hits = cp.collectItems().map((it) => it.label);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  sidebarHits: model.filtered('架构复盘').map((t) => t.thread_key),\n"
        "  serverQuery: model.serverQuery, paletteKeys, hits,\n"
        "}));"
    )
    assert out["sidebarHits"] == ["web:old"]
    assert out["serverQuery"] == "架构复盘"
    assert out["paletteKeys"] == ["○ 新会话"]
    assert out["hits"] == ["○ 今天吃什么"]


def test_composer_drops_empty_attachment_entries() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const composer = makeComposer(ComposerController, {\n"
        "  api: async () => ({}),\n"
        "  currentThread: () => 'web:t',\n"
        "});\n"
        "const att = { attachment_id: 'a1', filename: 'a.txt' };\n"
        "composer.pendingByThread.set('web:t', [att]);\n"
        "composer.afterSend({\n"
        "  threadKey: 'web:t', isCurrent: () => true, text: 'hi', atts: [att],\n"
        "  data: { steered: false, task_id: 't1' },\n"
        "});\n"
        "const afterSendHas = composer.pendingByThread.has('web:t');\n"
        "composer.pendingByThread.set('web:t', [att]);\n"
        "composer.renderAtts('web:t');\n"
        "composer.attBar.children[0].children[1].onclick();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  afterSendHas, afterRemoveHas: composer.pendingByThread.has('web:t'),\n"
        "}));"
    )
    assert out["afterSendHas"] is False
    assert out["afterRemoveHas"] is False


def test_slash_menu_enter_runs_highlighted_command() -> None:
    out = _run_node(
        f"import {{ CommandPalette }} from '{_STATIC}palette.js';\n"
        "const pEls = makePaletteEls();\n"
        "const picked = [];\n"
        "const palette = new CommandPalette(fakeDoc, pEls, {\n"
        "  slashCommands: () => [\n"
        "    { cmd: '/new', run: () => picked.push('new') },\n"
        "    { cmd: '/sessions', run: () => picked.push('sessions') },\n"
        "  ],\n"
        "  clearComposer: () => {},\n"
        "});\n"
        "palette.updateSlash('/');\n"
        "palette.handleSlashKey({ key: 'ArrowDown', preventDefault: () => {} });\n"
        "const handled = palette.handleSlashKey({\n"
        "  key: 'Enter', shiftKey: false, preventDefault: () => {},\n"
        "});\n"
        "process.stdout.write(JSON.stringify({ handled, picked }));"
    )
    assert out["handled"] is True
    assert out["picked"] == ["sessions"]


def test_global_ui_uses_injected_doc_without_global_document() -> None:
    out = _run_node(
        f"import {{ bindGlobalUi }} from '{_STATIC}controls.js';\n"
        "delete globalThis.document;\n"
        "const events = [];\n"
        "const win = new FakeEl();\n"
        "const doc = Object.assign(new FakeEl(), {\n"
        "  getElementById: fakeDoc.getElementById,\n"
        "});\n"
        "bindGlobalUi(doc, win, {\n"
        "  onLogin: () => {}, onDropFiles: () => events.push('drop'),\n"
        "  onTogglePalette: () => events.push('palette'),\n"
        "  onEscape: () => {}, onHashThread: (tk) => events.push(tk),\n"
        "});\n"
        "doc.listeners.drop({\n"
        "  dataTransfer: { files: [1] }, preventDefault: () => {},\n"
        "});\n"
        "doc.listeners.keydown({\n"
        "  metaKey: true, key: 'k', preventDefault: () => {},\n"
        "});\n"
        "globalThis.location.hash = '#web%3A1';\n"
        "win.listeners.hashchange();\n"
        "process.stdout.write(JSON.stringify({ events }));"
    )
    assert out["events"] == ["drop", "palette", "web:1"]


def test_mobile_arch_toggle_syncs_desktop_and_mobile_buttons() -> None:
    out = _run_node(
        f"import {{ ThreadActions }} from '{_STATIC}thread_actions.js';\n"
        "const model = { showArchived: false, toggleArchived() {\n"
        "  this.showArchived = !this.showArchived; return this.showArchived;\n"
        "} };\n"
        "let refreshed = 0;\n"
        "const actions = new ThreadActions(fakeDoc, {\n"
        "  model, refreshThreads: () => { refreshed++; },\n"
        "});\n"
        "actions.toggleArchived();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  desktop: fakeDoc.getElementById('archToggleBtn').textContent,\n"
        "  mobile: fakeDoc.getElementById('mArchToggleBtn').textContent,\n"
        "  refreshed,\n"
        "}));"
    )
    assert out["desktop"] == "隐藏归档"
    assert out["mobile"] == "隐藏归档"
    assert out["refreshed"] == 1


def test_search_inputs_sync_across_viewports_and_ignore_ime_enter() -> None:
    out = _run_node(
        f"import {{ bindConfigEvents }} from '{_STATIC}bindings.js';\n"
        "const selected = [];\n"
        "const composer = {\n"
        "  doc: fakeDoc,\n"
        "  wsInput: new FakeEl(), mWsInput: new FakeEl(),\n"
        "  specSel: new FakeEl(), mSpecSel: new FakeEl(),\n"
        "};\n"
        "const palette = {\n"
        "  els: {\n"
        "    input: new FakeEl(), overlay: new FakeEl(),\n"
        "  },\n"
        "};\n"
        "bindConfigEvents(composer, palette, {\n"
        "  renderThreadLists: () => {}, searchThreads: () => {},\n"
        "  firstMatch: () => ({ thread_key: 'web:wrong' }),\n"
        "  selectThread: (tk) => selected.push(tk),\n"
        "  focusWorkspace: () => {},\n"
        "});\n"
        "const mobile = fakeDoc.getElementById('mSearch');\n"
        "const desktop = fakeDoc.getElementById('sideSearch');\n"
        "mobile.value = '移动查询';\n"
        "mobile.listeners.input();\n"
        "desktop.listeners.keydown({ key: 'Enter', isComposing: true });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  synced: desktop.value, selected,\n"
        "}));"
    )
    assert out["synced"] == "移动查询"
    assert out["selected"] == []


def test_internal_anchor_prefers_own_turn_on_duplicate_headings() -> None:
    out = _run_node(
        f"import {{ bindInternalAnchors }} from '{_STATIC}controls.js';\n"
        "const scrolled = [];\n"
        "const h1 = new FakeEl('h2');\n"
        "const h2 = new FakeEl('h2');\n"
        "h1.scrollIntoView = () => scrolled.push('old-turn');\n"
        "h2.scrollIntoView = () => scrolled.push('own-turn');\n"
        "fakeDoc.getElementById('md-summary').scrollIntoView = h1.scrollIntoView;\n"
        "const root = new FakeEl();\n"
        "const turn = new FakeEl('section');\n"
        "turn.className = 'turn';\n"
        "turn.querySelector = (sel) => (sel === '#md-summary' ? h2 : null);\n"
        "const link = new FakeEl('a');\n"
        "link.setAttribute('href', '#summary');\n"
        "turn.appendChild(link);\n"
        "root.appendChild(turn);\n"
        "bindInternalAnchors(root, fakeDoc);\n"
        "root.listeners.click({ target: link, preventDefault: () => {} });\n"
        "process.stdout.write(JSON.stringify({ scrolled }));"
    )
    assert out["scrolled"] == ["own-turn"]


def test_inflight_submit_clears_draft_and_waits_for_pending_upload() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const posted = [];\n"
        "let releaseUpload = null;\n"
        "let releaseSend = null;\n"
        "const upGate = new Promise((r) => { releaseUpload = r; });\n"
        "const sendGate = new Promise((r) => { releaseSend = r; });\n"
        "const composer = makeComposer(ComposerController, {\n"
        "  api: async (url) => {\n"
        "    if (url === '/api/attachments') {\n"
        "      await upGate;\n"
        "      return {\n"
        "        ok: true,\n"
        "        json: async () => ({\n"
        "          attachment_id: 'att1', filename: 'shot.png',\n"
        "        }),\n"
        "      };\n"
        "    }\n"
        "    posted.push(url);\n"
        "    await sendGate;\n"
        "    return {\n"
        "      ok: true, json: async () => ({ ok: true, task_id: 't1' }),\n"
        "    };\n"
        "  },\n"
        "});\n"
        "const upload = composer.uploadFiles([{ name: 'shot.png' }], 'web:a');\n"
        "composer.input.value = 'what is this?';\n"
        "const sending = composer.submit('web:a', () => true);\n"
        "releaseUpload();\n"
        "await upload;\n"
        "await Promise.resolve();\n"
        "await Promise.resolve();\n"
        "const draftDuringFlight = composer.input.value;\n"
        "releaseSend();\n"
        "await sending;\n"
        "const rest = composer.attachmentsFor('web:a');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  draftDuringFlight, posted, leftover: rest.length,\n"
        "}));"
    )
    assert out["draftDuringFlight"] == ""
    assert out["posted"] == ["/api/threads/web%3Aa/messages"]
    assert out["leftover"] == 0


def test_typed_resume_clears_pending_approval_bar() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const approvals = [];\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onApproval: (a) => approvals.push(a?.id || null),\n"
        "});\n"
        "feed.appendUserMessage('start', 't1');\n"
        "approvals.length = 0;\n"
        "feed.applyEvent({\n"
        "  kind: 'need_decision', task_id: 't1',\n"
        "  payload: { approval_id: 't1', text: 'proceed?' },\n"
        "});\n"
        "feed.appendUserMessage('yes go ahead', 't1');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  approvals, finalApproval: feed.approvalId,\n"
        "}));"
    )
    assert out["approvals"] == ["t1", None]
    assert out["finalApproval"] == ""


def test_typed_resume_steer_replays_once_and_clears_approval() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const decision = { kind: 'need_decision', task_id: 't1', seq: 1,\n"
        "  payload: { approval_id: 't1', text: 'deploy?' } };\n"
        "const echo = { kind: 'state_sync', task_id: 't1', seq: 2,\n"
        "  payload: { state: 'steered', text: 'Yes, staging only' } };\n"
        "const liveApprovals = [];\n"
        "const onLive = (a) => liveApprovals.push(a?.id || null);\n"
        "const live = makeFeedView(FeedView, { onApproval: onLive });\n"
        "live.appendUserMessage('deploy?', 't1');\n"
        "live.applyEvent(decision);\n"
        "live.appendUserMessage('Yes, staging only', 't1', { isSteer: true });\n"
        "const approvalAfterSend = live.approvalId;\n"
        "live.applyEvent(echo);\n"
        "const replayApprovals = [];\n"
        "const onReplay = (a) => replayApprovals.push(a?.id || null);\n"
        "const replay = makeFeedView(FeedView, { onApproval: onReplay });\n"
        "replay.applyHistory(\n"
        "  [{ task_id: 't1', prompt: 'deploy?', status: 'done' }],\n"
        "  [decision, echo, { kind: 'final', task_id: 't1', seq: 3,\n"
        "    payload: { text: 'done' } }],\n"
        ");\n"
        "const count = (f) => f.turns.get('t1')\n"
        "  .root.querySelectorAll('.user-line').length;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  approvalAfterSend, liveLines: count(live),\n"
        "  replayLines: count(replay), replayApprovals,\n"
        "}));"
    )
    assert out["approvalAfterSend"] == ""
    assert out["liveLines"] == 2
    assert out["replayLines"] == 2
    assert out["replayApprovals"][-1] is None


def test_failed_send_restores_draft_after_thread_switch_roundtrip() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const notices = [];\n"
        "const composer = makeComposer(ComposerController, {\n"
        "  notify: (m) => notices.push(m),\n"
        "  api: async () => ({ ok: false, status: 500 }),\n"
        "});\n"
        "composer.input.value = 'keep my draft';\n"
        "await composer.submit('web:a', () => false);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  draft: composer.input.value, notices,\n"
        "}));"
    )
    assert out["draft"] == "keep my draft"
    assert len(out["notices"]) == 1
    assert "500" in out["notices"][0]


def test_failed_send_saves_offscreen_draft_and_merges_newer_input() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "let cur = 'web:b';\n"
        "const notices = [];\n"
        "const composer = makeComposer(ComposerController, {\n"
        "  currentThread: () => cur,\n"
        "  notify: (m) => notices.push(m),\n"
        "  api: async () => ({ ok: false, status: 500 }),\n"
        "});\n"
        "composer.input.value = 'b draft';\n"
        "await composer.submit('web:a', () => false);\n"
        "const afterOffscreen = composer.input.value;\n"
        "composer.input.value = '';\n"
        "cur = 'web:a';\n"
        "composer.activateThread('web:a');\n"
        "const restored = composer.input.value;\n"
        "composer.input.value = 'first';\n"
        "const sending = composer.submit('web:a', () => true);\n"
        "composer.input.value = 'second';\n"
        "await sending;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  afterOffscreen, restored, merged: composer.input.value,\n"
        "  notices: notices.length,\n"
        "}));"
    )
    assert out["afterOffscreen"] == "b draft"
    assert out["restored"] == "b draft"
    assert out["merged"] == "first\nsecond"
    assert out["notices"] == 1


def test_thread_switch_roundtrip_preserves_per_thread_drafts() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "let cur = 'web:a';\n"
        "let fail = false;\n"
        "const composer = makeComposer(ComposerController, {\n"
        "  currentThread: () => cur,\n"
        "  api: async () => ({ ok: !fail, status: fail ? 500 : 200,\n"
        "    json: async () => ({ ok: true, task_id: 't1' }) }),\n"
        "});\n"
        "composer.input.value = 'msg for A';\n"
        "const sending = composer.submit('web:a', () => cur === 'web:a');\n"
        "cur = 'web:b';\n"
        "composer.activateThread('web:b');\n"
        "composer.input.value = 'draft for B';\n"
        "fail = true;\n"
        "await sending;\n"
        "const inBAfterFail = composer.input.value;\n"
        "cur = 'web:a';\n"
        "composer.activateThread('web:a');\n"
        "const inAAfterSwitch = composer.input.value;\n"
        "cur = 'web:b';\n"
        "composer.activateThread('web:b');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  inBAfterFail, inAAfterSwitch, inB: composer.input.value,\n"
        "}));"
    )
    assert out["inBAfterFail"] == "draft for B"
    assert out["inAAfterSwitch"] == "msg for A"
    assert out["inB"] == "draft for B"


def test_history_failure_schedules_retry_until_online() -> None:
    out = _run_node(
        f"import {{ ThreadSession }} from '{_STATIC}session.js';\n"
        "const timers = new Map();\n"
        "let nextId = 1;\n"
        "globalThis.setTimeout = (fn) => {\n"
        "  const id = nextId++; timers.set(id, fn); return id;\n"
        "};\n"
        "globalThis.clearTimeout = (id) => { timers.delete(id); };\n"
        "let calls = 0;\n"
        "const states = [];\n"
        "const errors = [];\n"
        "let subscribed = 0;\n"
        "const session = new ThreadSession({\n"
        "  fetchImpl: async () => {\n"
        "    calls++;\n"
        "    if (calls === 1) { return { ok: false, status: 503 }; }\n"
        "    const data = { events: [], turns: [] };\n"
        "    return { ok: true, json: async () => data };\n"
        "  },\n"
        "  eventSourceFactory: () => {\n"
        "    subscribed++;\n"
        "    return { close: () => {} };\n"
        "  },\n"
        "});\n"
        "const handlers = {\n"
        "  onConnState: (s) => states.push(s),\n"
        "  onError: (e) => errors.push(e),\n"
        "  onHistory: () => {}, onEvent: () => {},\n"
        "};\n"
        "await session.open('web:retry', handlers);\n"
        "const scheduled = timers.size;\n"
        "for (const fn of [...timers.values()]) { fn(); }\n"
        "await new Promise((r) => setImmediate(r));\n"
        "await new Promise((r) => setImmediate(r));\n"
        "process.stdout.write(JSON.stringify({\n"
        "  scheduled, calls, subscribed, errors: errors.length, states,\n"
        "}));"
    )
    assert out["scheduled"] == 1
    assert out["calls"] == 2
    assert out["subscribed"] == 1
    assert out["errors"] == 1


def test_global_escape_backs_subpalette_to_root_when_unfocused() -> None:
    out = _run_node(
        f"import {{ CommandPalette }} from '{_STATIC}palette.js';\n"
        "const pEls = makePaletteEls();\n"
        "pEls.overlay.classList.add('hidden');\n"
        "const palette = new CommandPalette(fakeDoc, pEls, {\n"
        "  commands: () => [], starterItems: () => [], sessionItems: () => [],\n"
        "  getContext: () => ({ theme: 'amber' }),\n"
        "  refreshThreads: () => {}, focusComposer: () => {},\n"
        "});\n"
        "palette.open('theme');\n"
        "if (palette.isOpen()) {\n"
        "  palette.backOrClose();\n"
        "}\n"
        "process.stdout.write(JSON.stringify({\n"
        "  mode: palette.mode, open: palette.isOpen(),\n"
        "}));"
    )
    assert out["mode"] == "root"
    assert out["open"] is True


def test_palette_debounce_skips_local_modes_and_closed_state() -> None:
    out = _run_node(
        f"import {{ bindConfigEvents }} from '{_STATIC}bindings.js';\n"
        "let pending = null;\n"
        "globalThis.setTimeout = (fn) => { pending = fn; return 1; };\n"
        "globalThis.clearTimeout = () => { pending = null; };\n"
        "const searches = [];\n"
        "const composer = {\n"
        "  doc: fakeDoc, wsInput: new FakeEl(), mWsInput: new FakeEl(),\n"
        "  specSel: new FakeEl(), mSpecSel: new FakeEl(),\n"
        "};\n"
        "const palette = {\n"
        "  mode: 'theme', open: true, index: 0, render: () => {},\n"
        "  isOpen() { return this.open; },\n"
        "  els: { input: new FakeEl(), overlay: new FakeEl() },\n"
        "};\n"
        "bindConfigEvents(composer, palette, {\n"
        "  renderThreadLists: () => {}, searchThreads: () => {},\n"
        "  searchPalette: (q) => searches.push(q), firstMatch: () => null,\n"
        "  selectThread: () => {}, focusWorkspace: () => {},\n"
        "});\n"
        "const fire = () => {\n"
        "  palette.els.input.listeners.input();\n"
        "  const fn = pending; pending = null; fn?.();\n"
        "};\n"
        "palette.els.input.value = 'amber';\n"
        "fire();\n"
        "palette.mode = 'root';\n"
        "palette.open = false;\n"
        "fire();\n"
        "palette.open = true;\n"
        "palette.els.input.value = '架构';\n"
        "fire();\n"
        "process.stdout.write(JSON.stringify({ searches }));"
    )
    assert out["searches"] == ["架构"]


def test_session_reports_retry_on_history_failure_without_connecting() -> None:
    # Boot already starts in `connecting`; session.open() must not emit a fake
    # `connecting…` on every switch (Issue #175), only real failures.
    out = _run_node(
        f"import {{ ThreadSession }} from '{_STATIC}session.js';\n"
        "const states = [];\n"
        "const session = new ThreadSession({\n"
        "  fetchImpl: async () => ({ ok: false, status: 500 }),\n"
        "  eventSourceFactory: () => ({ close: () => {} }),\n"
        "});\n"
        "await session.open('web:a', {\n"
        "  onConnState: (s) => states.push(s), onError: () => {},\n"
        "  onHistory: () => {}, onEvent: () => {},\n"
        "});\n"
        "session.close();\n"
        "process.stdout.write(JSON.stringify({ states }));"
    )
    assert out["states"] == ["retry…"]


def test_sse_reports_live_only_after_open() -> None:
    out = _run_node(
        f"import {{ ThreadSession }} from '{_STATIC}session.js';\n"
        "let src = null;\n"
        "const states = [];\n"
        "const session = new ThreadSession({\n"
        "  fetchImpl: async () => ({}),\n"
        "  eventSourceFactory: () => {\n"
        "    src = { close: () => {} };\n"
        "    return src;\n"
        "  },\n"
        "});\n"
        "const generation = session.begin('web:a');\n"
        "session.connect({\n"
        "  threadKey: 'web:a', generation,\n"
        "  handlers: { onConnState: (s) => states.push(s), onEvent: () => {} },\n"
        "});\n"
        "const beforeOpen = [...states];\n"
        "src.onopen?.();\n"
        "process.stdout.write(JSON.stringify({ beforeOpen, states }));"
    )
    assert out["beforeOpen"] == []
    assert out["states"] == ["live"]


def test_local_titles_cache_is_bounded() -> None:
    out = _run_node(
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const model = new ThreadListModel();\n"
        "for (let i = 0; i < 300; i++) {\n"
        "  model.rememberTitle('web:' + i, 'title ' + i);\n"
        "}\n"
        "process.stdout.write(JSON.stringify({\n"
        "  size: Object.keys(model.localTitles).length,\n"
        "  newest: model.localTitles['web:299'],\n"
        "}));"
    )
    assert out["size"] <= 256
    assert out["newest"] == "title 299"


def test_unknown_slash_preserves_draft_and_paths_send_normally() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const sent = [];\n"
        "const notices = [];\n"
        "const composer = makeComposer(ComposerController, {\n"
        "  api: async (url, opt) => {\n"
        "    sent.push(JSON.parse(opt.body).text);\n"
        "    return {\n"
        "      ok: true, json: async () => ({ ok: true, task_id: 't' }),\n"
        "    };\n"
        "  },\n"
        "  slashCommands: () => [{ cmd: '/help', run: () => {} }],\n"
        "  notify: (m) => notices.push(m),\n"
        "});\n"
        "composer.input.value = '/Users/user/Projects/nika-bot check this repo';\n"
        "await composer.submit('web:a', () => true);\n"
        "composer.input.value = '/tmp/shot.png';\n"
        "await composer.submit('web:a', () => true);\n"
        "composer.input.value = '/hepl';\n"
        "await composer.submit('web:a', () => true);\n"
        "composer.input.value = '/theem midnight';\n"
        "await composer.submit('web:a', () => true);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  sent, draft: composer.input.value, notices,\n"
        "}));"
    )
    assert out["sent"] == [
        "/Users/user/Projects/nika-bot check this repo",
        "/tmp/shot.png",
    ]
    assert out["draft"] == "/theem midnight"
    assert len(out["notices"]) == 2
    assert all("unknown command" in n for n in out["notices"])


def test_palette_index_clamps_to_zero_when_async_matches_arrive() -> None:
    out = _run_node(
        f"import {{ CommandPalette }} from '{_STATIC}palette.js';\n"
        "const pEls = makePaletteEls();\n"
        "let items = [];\n"
        "let ran = 0;\n"
        "const palette = new CommandPalette(fakeDoc, pEls, {\n"
        "  commands: () => items, starterItems: () => [], sessionItems: () => [],\n"
        "  refreshThreads: () => {}, focusComposer: () => {},\n"
        "});\n"
        "palette.open('root');\n"
        "palette.handleKey({ key: 'ArrowDown', preventDefault: () => {} });\n"
        "const emptyIdx = palette.index;\n"
        "items = [{ label: 'hit', hint: '', run: () => { ran++; } }];\n"
        "palette.render();\n"
        "palette.handleKey({ key: 'Enter', preventDefault: () => {} });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  emptyIdx, healedIdx: palette.index, ran,\n"
        "}));"
    )
    assert out["healedIdx"] == 0
    assert out["ran"] == 1


def test_palette_escape_stops_propagation_and_backs_to_root() -> None:
    out = _run_node(
        f"import {{ CommandPalette }} from '{_STATIC}palette.js';\n"
        f"import {{ bindGlobalUi }} from '{_STATIC}controls.js';\n"
        "const pEls = makePaletteEls();\n"
        "pEls.overlay.classList.add('hidden');\n"
        "let mobileResets = 0;\n"
        "const palette = new CommandPalette(fakeDoc, pEls, {\n"
        "  commands: () => [], starterItems: () => [], sessionItems: () => [],\n"
        "  getContext: () => ({ theme: 'amber' }),\n"
        "  refreshThreads: () => {}, focusComposer: () => {},\n"
        "});\n"
        "const doc = Object.assign(new FakeEl(), {\n"
        "  getElementById: fakeDoc.getElementById,\n"
        "});\n"
        "bindGlobalUi(doc, new FakeEl(), {\n"
        "  onLogin: () => {}, onDropFiles: () => {}, onTogglePalette: () => {},\n"
        "  onEscape: () => {\n"
        "    if (palette.isOpen()) { palette.close(); }\n"
        "    else { mobileResets++; }\n"
        "  },\n"
        "  onHashThread: () => {},\n"
        "});\n"
        "const pressEscape = () => {\n"
        "  let stopped = false;\n"
        "  const ev = {\n"
        "    key: 'Escape', preventDefault: () => {},\n"
        "    stopPropagation: () => { stopped = true; },\n"
        "  };\n"
        "  palette.handleKey(ev);\n"
        "  if (!stopped) { doc.listeners.keydown(ev); }\n"
        "};\n"
        "palette.open('theme');\n"
        "pressEscape();\n"
        "const afterSub = { mode: palette.mode, open: palette.isOpen() };\n"
        "pressEscape();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  afterSub, afterRoot: palette.isOpen(), mobileResets,\n"
        "}));"
    )
    assert out["afterSub"] == {"mode": "root", "open": True}
    assert out["afterRoot"] is False
    assert out["mobileResets"] == 0


def test_composer_submit_lock_is_scoped_per_thread() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const urls = [];\n"
        "let release = null;\n"
        "const gate = new Promise((r) => { release = r; });\n"
        "const composer = makeComposer(ComposerController, {\n"
        "  api: async (url) => {\n"
        "    urls.push(url);\n"
        "    if (url.includes('web%3Aa')) { await gate; }\n"
        "    return {\n"
        "      ok: true, json: async () => ({ ok: true, task_id: 't' }),\n"
        "    };\n"
        "  },\n"
        "});\n"
        "composer.input.value = 'msg a';\n"
        "const pa = composer.submit('web:a', () => true);\n"
        "await composer.submit('web:a', () => true);\n"
        "composer.input.value = 'msg b';\n"
        "const pb = composer.submit('web:b', () => false);\n"
        "await pb;\n"
        "release();\n"
        "await pa;\n"
        "process.stdout.write(JSON.stringify({ urls }));"
    )
    assert len(out["urls"]) == 2
    assert out["urls"].count("/api/threads/web%3Aa/messages") == 1
    assert out["urls"].count("/api/threads/web%3Ab/messages") == 1


def test_composer_constructor_defers_thread_binding_until_activation() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "let ready = false;\n"
        "const composer = makeComposer(ComposerController, {\n"
        "  currentThread: () => {\n"
        "    if (!ready) { throw new Error('nav not ready'); }\n"
        "    return 'web:a';\n"
        "  },\n"
        "  api: async () => ({}),\n"
        "});\n"
        "composer.input.value = 'early';\n"
        "ready = true;\n"
        "composer.activateThread('web:a');\n"
        "process.stdout.write(JSON.stringify({ ok: true }));"
    )
    assert out["ok"] is True


def test_boot_banner_renders_text_only_without_starter_hooks() -> None:
    out = _run_node(
        f"import {{ buildBootBanner }} from '{_STATIC}sidebar.js';\n"
        "const banner = buildBootBanner(fakeDoc);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  cls: banner.className, children: banner.children.length,\n"
        "  html: banner.innerHTML,\n"
        "}));"
    )
    assert out["cls"] == "boot-banner"
    assert out["children"] == 0
    assert "boot-starter" not in out["html"]



def test_decide_guards_double_click_and_keeps_newer_approval() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ ThreadActions }} from '{_STATIC}thread_actions.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "let posts = 0;\n"
        "let release = null;\n"
        "const gate = new Promise((r) => { release = r; });\n"
        "const notices = [];\n"
        "const actions = new ThreadActions(fakeDoc, {\n"
        "  feed, currentThread: () => 'web:a', session: { generation: 1 },\n"
        "  api: async () => {\n"
        "    posts++;\n"
        "    await gate;\n"
        "    return { ok: true, json: async () => ({ ok: true }) };\n"
        "  },\n"
        "  notify: (msg) => notices.push(msg),\n"
        "});\n"
        "const ask = (text) => feed.applyEvent({\n"
        "  kind: 'need_decision', task_id: 't1', payload: { approval_id: 't1', text },\n"
        "});\n"
        "ask('first?');\n"
        "const p1 = actions.decide('approve');\n"
        "const p2 = actions.decide('approve');\n"
        "ask('second?');\n"
        "release();\n"
        "await Promise.all([p1, p2]);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  posts, notices, approvalStillOpen: feed.approvalId,\n"
        "}));"
    )
    assert out["posts"] == 1
    assert out["notices"] == []
    assert out["approvalStillOpen"] == "t1"


def test_archive_relies_on_sse_notice_without_duplicate() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ ThreadActions }} from '{_STATIC}thread_actions.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "const actions = new ThreadActions(fakeDoc, {\n"
        "  closePalette: () => {}, currentThread: () => 'web:a',\n"
        "  session: { generation: 1 },\n"
        "  api: async () => {\n"
        "    feed.applyEvent({\n"
        "      kind: 'state_sync', task_id: '',\n"
        "      payload: { state: 'archived', source: 'web' },\n"
        "    });\n"
        "    return { ok: true, json: async () => ({ ok: true }) };\n"
        "  },\n"
        "  refreshThreads: async () => {},\n"
        "  notify: (msg) => feed.appendSystem(msg),\n"
        "});\n"
        "await actions.archiveCurrent();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  sysLines: feed.inner.children\n"
        "    .filter((el) => el.className === 'sys-line')\n"
        "    .map((el) => el.textContent),\n"
        "}));"
    )
    assert out["sysLines"] == ["📦 话题已归档"]


def test_empty_hash_anchor_does_not_throw() -> None:
    out = _run_node(
        f"import {{ bindInternalAnchors }} from '{_STATIC}controls.js';\n"
        "const root = new FakeEl();\n"
        "const turn = new FakeEl('section');\n"
        "turn.className = 'turn';\n"
        "turn.querySelector = (sel) => {\n"
        "  if (sel === '#') { throw new SyntaxError('bad selector'); }\n"
        "  return null;\n"
        "};\n"
        "const link = new FakeEl('a');\n"
        "link.setAttribute('href', '#');\n"
        "turn.appendChild(link);\n"
        "root.appendChild(turn);\n"
        "bindInternalAnchors(root, fakeDoc);\n"
        "let prevented = false;\n"
        "root.listeners.click({\n"
        "  target: link, preventDefault: () => { prevented = true; },\n"
        "});\n"
        "process.stdout.write(JSON.stringify({ prevented }));"
    )
    assert out["prevented"] is True


def test_archive_requires_explicit_ok_from_server() -> None:
    out = _run_node(
        f"import {{ ThreadActions }} from '{_STATIC}thread_actions.js';\n"
        "const notices = [];\n"
        "let refreshed = 0;\n"
        "const actions = new ThreadActions(fakeDoc, {\n"
        "  closePalette: () => {}, currentThread: () => 'web:a',\n"
        "  session: { generation: 1 },\n"
        "  api: async () => ({ ok: true, json: async () => ({}) }),\n"
        "  refreshThreads: async () => { refreshed++; },\n"
        "  notify: (msg) => notices.push(msg),\n"
        "});\n"
        "await actions.archiveCurrent();\n"
        "process.stdout.write(JSON.stringify({ notices, refreshed }));"
    )
    assert len(out["notices"]) == 1
    assert out["refreshed"] == 0
    assert "归档失败" in out["notices"][0]


def test_archive_notice_does_not_leak_after_thread_switch() -> None:
    out = _run_node(
        f"import {{ ThreadActions }} from '{_STATIC}thread_actions.js';\n"
        "let cur = 'web:a';\n"
        "let gen = 1;\n"
        "let release = null;\n"
        "const gate = new Promise((r) => { release = r; });\n"
        "const notices = [];\n"
        "const actions = new ThreadActions(fakeDoc, {\n"
        "  closePalette: () => {}, currentThread: () => cur,\n"
        "  session: { get generation() { return gen; } },\n"
        "  api: async () => {\n"
        "    await gate;\n"
        "    return { ok: true, json: async () => ({ ok: true }) };\n"
        "  },\n"
        "  refreshThreads: async () => {},\n"
        "  notify: (msg) => notices.push({ cur, msg }),\n"
        "});\n"
        "const pending = actions.archiveCurrent();\n"
        "cur = 'web:b';\n"
        "gen = 2;\n"
        "release();\n"
        "await pending;\n"
        "process.stdout.write(JSON.stringify({ notices }));"
    )
    assert out["notices"] == []


def test_blocked_task_settles_live_and_after_reload_and_resumes() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const runs = [];\n"
        "const live = makeFeedView(FeedView, {\n"
        "  onRunning: (r) => runs.push(r),\n"
        "});\n"
        "live.appendUserMessage('do it', 't1', { specialist: 'coder' });\n"
        "live.applyEvent({\n"
        "  kind: 'final', task_id: 't1', specialist: 'coder',\n"
        "  payload: { text: 'waiting on X', alert_reason: 'blocked' },\n"
        "});\n"
        "const blockedView = live.turns.get('t1');\n"
        "const blockedState = {\n"
        "  running: runs.at(-1),\n"
        "  isBlocked: blockedView.isBlocked,\n"
        "  active: live.activeTasks.has('t1'),\n"
        "  actions: Boolean(blockedView.root.querySelector('.turn-actions')),\n"
        "};\n"
        "// Same task_id one-click resume must reopen running and stream.\n"
        "live.applyEvent({\n"
        "  kind: 'state_sync', task_id: 't1', specialist: 'coder',\n"
        "  payload: { state: 'running' },\n"
        "});\n"
        "const resumedRunning = runs.at(-1);\n"
        "const resumedPhase = live.taskProgress.get('t1')?.phase;\n"
        "live.applyEvent({\n"
        "  kind: 'text_delta', task_id: 't1', specialist: 'coder',\n"
        "  payload: { step: 2, delta: 'resumed tail' },\n"
        "});\n"
        "live.frames.flushNow({ follow: false });\n"
        "const replayRuns = [];\n"
        "const replay = makeFeedView(FeedView, {\n"
        "  onRunning: (r) => replayRuns.push(r),\n"
        "});\n"
        "replay.applyHistory([\n"
        "  { task_id: 't1', prompt: 'do it', status: 'blocked',\n"
        "    kind: 'ingress', specialist: 'coder' },\n"
        "], []);\n"
        "const doneRuns = [];\n"
        "const done = makeFeedView(FeedView, {\n"
        "  onRunning: (r) => doneRuns.push(r),\n"
        "});\n"
        "done.appendUserMessage('do it', 't2', { specialist: 'coder' });\n"
        "done.applyEvent({\n"
        "  kind: 'final', task_id: 't2', specialist: 'coder',\n"
        "  payload: { text: 'ok', alert_reason: '' },\n"
        "});\n"
        "process.stdout.write(JSON.stringify({\n"
        "  blockedState, resumedRunning, resumedPhase,\n"
        "  resumedBlocked: blockedView.isBlocked,\n"
        "  resumedText: blockedView.composeText(),\n"
        "  replay: replayRuns.at(-1),\n"
        "  replayActions: Boolean(\n"
        "    replay.turns.get('t1').root.querySelector('.turn-actions'),\n"
        "  ),\n"
        "  done: doneRuns.at(-1),\n"
        "}));"
    )
    assert out["blockedState"] == {
        "running": False,
        "isBlocked": True,
        "active": False,
        "actions": True,
    }
    assert out["resumedRunning"] is True
    assert out["resumedPhase"] == "running"
    assert out["resumedBlocked"] is False
    assert "resumed tail" in out["resumedText"]
    assert out["replay"] is False
    assert out["replayActions"] is True
    assert out["done"] is False


def test_send_failure_notice_does_not_leak_after_thread_switch() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "let cur = 'web:a';\n"
        "let release = null;\n"
        "const gate = new Promise((r) => { release = r; });\n"
        "const notices = [];\n"
        "const composer = makeComposer(ComposerController, {\n"
        "  currentThread: () => cur,\n"
        "  api: async () => {\n"
        "    await gate;\n"
        "    return { ok: false, status: 409 };\n"
        "  },\n"
        "  notify: (msg) => notices.push({ cur, msg }),\n"
        "});\n"
        "composer.activateThread('web:a');\n"
        "composer.input.value = 'hello from a';\n"
        "const pending = composer.submit('web:a', () => cur === 'web:a');\n"
        "cur = 'web:b';\n"
        "composer.activateThread('web:b');\n"
        "release();\n"
        "await pending;\n"
        "const bValue = composer.input.value;\n"
        "cur = 'web:a';\n"
        "composer.activateThread('web:a');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  notices, bValue, aValue: composer.input.value,\n"
        "}));"
    )
    assert out["notices"] == []
    assert out["bValue"] == ""
    assert out["aValue"] == "hello from a"


def test_block_containers_keeps_low_level_helpers_private() -> None:
    out = _run_node(
        f"import * as mod from '{_STATIC}block_containers.js';\n"
        "process.stdout.write(JSON.stringify(Object.keys(mod)));"
    )
    assert "CONTAINER_PREFIX_RE" not in out
    assert "LEADING_QUOTES_RE" not in out
    assert "containerCloserPrefix" not in out


def test_agent_select_defaults_to_main_without_auto_option() -> None:
    out = _run_node(
        f"import {{ renderAgentOptions }} from '{_STATIC}sidebar.js';\n"
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "renderAgentOptions(fakeDoc);\n"
        "const desktop = fakeDoc.getElementById('specSel');\n"
        "const mobile = fakeDoc.getElementById('mSpecSel');\n"
        "const composer = makeComposer(ComposerController);\n"
        "composer.setSpecialist('');\n"
        "const defaultBody = composer.messageBody('follow up', []);\n"
        "composer.setSpecialist('coder');\n"
        "const coderBody = composer.messageBody('explicit', []);\n"
        "composer.setSpecialist('');\n"
        "const values = desktop.children.map((o) => o.value);\n"
        "const labels = desktop.children.map((o) => o.textContent);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  desktopFirst: desktop.children[0].value,\n"
        "  mobileFirst: mobile.children[0].value,\n"
        "  hasAuto: values.includes('') || labels.includes('auto'),\n"
        "  defaultSpec: defaultBody.specialist,\n"
        "  coderSpec: coderBody.specialist,\n"
        "  bothReset: mobile.value === 'main' && desktop.value === 'main',\n"
        "}));"
    )
    assert out["desktopFirst"] == "main"
    assert out["mobileFirst"] == "main"
    assert out["hasAuto"] is False
    assert out["defaultSpec"] == "main"
    assert out["coderSpec"] == "coder"
    assert out["bothReset"] is True


def test_dispatch_child_startup_keeps_stop_visible_live_and_replay() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        "let nav = null;\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r, l) => nav.syncRunningUi(r, l),\n"
        "});\n"
        "const row = {\n"
        "  thread_key: 'web:d', active_task_id: 'p1', last_specialist: 'main',\n"
        "};\n"
        "const model = {\n"
        "  byKey: new Map([['web:d', row]]),\n"
        "  sourceFilter: '', showArchived: false,\n"
        "  select() {}, titleFor: () => 'd',\n"
        "};\n"
        "nav = new ThreadNavigator('web:d', {\n"
        "  doc: fakeDoc, model, feed,\n"
        "  sidebar: { renderContainer: () => {} },\n"
        "  session: { open: () => {} }, composer: { activateThread: () => {} },\n"
        "  palette: { isOpen: () => false }, api: async () => ({}),\n"
        "  setMobilePage: () => {},\n"
        "});\n"
        "const visible = () => !fakeDoc.getElementById('stopBtn')\n"
        "  .classList.contains('hidden');\n"
        "const settledEv = {\n"
        "  kind: 'state_sync', task_id: 'p1', seq: 2,\n"
        "  payload: { state: 'settled', source: 'system' },\n"
        "};\n"
        "feed.appendUserMessage('do it', 'p1');\n"
        "feed.applyEvent({ kind: 'step', task_id: 'p1', payload: { step: 1 } });\n"
        "row.active_task_id = 'c1';\n"
        "row.last_specialist = 'coder';\n"
        "feed.applyEvent(settledEv);\n"
        "const liveVisible = visible();\n"
        "feed.reset();\n"
        "feed.applyHistory([\n"
        "  { task_id: 'p1', prompt: 'do it', status: 'done' },\n"
        "], [settledEv]);\n"
        "const replayVisible = visible();\n"
        "feed.applyEvent({\n"
        "  kind: 'final', task_id: 'c1', payload: { text: 'done' },\n"
        "});\n"
        "const hiddenAfterChildFinal = !visible();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  liveVisible, replayVisible, hiddenAfterChildFinal,\n"
        "}));"
    )
    assert out["liveVisible"] is True
    assert out["replayVisible"] is True
    assert out["hiddenAfterChildFinal"] is True


def test_need_decision_resume_starts_fresh_step_rows() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "const emit = (kind, payload) => feed.applyEvent({\n"
        "  kind, task_id: 't1', specialist: 'coder', payload, seq: 1,\n"
        "});\n"
        "feed.appendUserMessage('go', 't1', { specialist: 'coder' });\n"
        "emit('step', { step: 1, channel: 'tool_call', name: 'read' });\n"
        "emit('step', { step: 2, channel: 'tool_call', name: 'report_task' });\n"
        "emit('need_decision', { approval_id: 'ap1', text: 'proceed?' });\n"
        "const view = feed.turns.get('t1');\n"
        "const waitingLabel = view.steps.toggle.textContent;\n"
        "emit('state_sync', { state: 'decided', decision: 'approve' });\n"
        "emit('step', { step: 1, channel: 'tool_call', name: 'ba' });\n"
        "emit('step', { step: 1, channel: 'tool_call', name: 'bash' });\n"
        "view.steps.toggle.onclick();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  waitingLabel,\n"
        "  resumedLabel: view.steps.toggle.textContent,\n"
        "  rows: view.steps.list.children.length,\n"
        "}));"
    )
    assert out["waitingLabel"] == "▸ 2 steps · waiting"
    assert out["resumedLabel"] == "▸ 1 step · tool_call: bash"
    assert out["rows"] == 1


def test_parallel_tool_calls_in_one_step_render_distinct_names() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "const emit = (payload) => feed.applyEvent({\n"
        "  kind: 'step', task_id: 't1', specialist: 'main', payload, seq: 1,\n"
        "});\n"
        "feed.appendUserMessage('go', 't1');\n"
        "const call = (step, index, name) => ({\n"
        "  step, index, channel: 'tool_call', name,\n"
        "});\n"
        "emit(call(1, 0, 'wiki_'));\n"
        "emit(call(1, 0, 'wiki_locate'));\n"
        "emit(call(1, 1, 'search_trace'));\n"
        "emit(call(1, 1, ''));\n"
        "const view = feed.turns.get('t1');\n"
        "const parallelLabel = view.steps.toggle.textContent;\n"
        "emit(call(2, undefined, 'ba'));\n"
        "emit(call(2, undefined, 'bash'));\n"
        "emit({ step: 3, status: 'running' });\n"
        "view.steps.toggle.onclick();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  parallelLabel,\n"
        "  finalLabel: view.steps.toggle.textContent,\n"
        "  rows: view.steps.list.children.length,\n"
        "}));"
    )
    expected = "tool_call: wiki_locate, search_trace"
    assert out["parallelLabel"] == "▸ 1 step · " + expected
    assert out["finalLabel"] == "▸ 3 steps · step 3 · running"
    assert out["rows"] == 3


def test_agent_bar_tracks_sessions_and_settles_errors() -> None:
    out = _run_node(
        f"import {{ AgentBar }} from '{_STATIC}agent_bar.js';\n"
        "const calls = [];\n"
        "globalThis.fetch = async (url, opt) => {\n"
        "  calls.push(JSON.parse(opt.body));\n"
        "  return { ok: true, json: async () => ({ ok: true }) };\n"
        "};\n"
        "const bar = new AgentBar(fakeDoc, new FakeEl(), { onFocus: () => {} });\n"
        "bar.reset('web:card');\n"
        "bar.load({\n"
        "  focus_specialist: 'main',\n"
        "  agents: [{ specialist: 'main', session_id: 's_main', status: 'running' }],\n"
        "});\n"
        "bar.applyEvent({ kind: 'step', specialist: 'coder', session_id: 's_coder', payload: {} });\n"
        "const running = bar.agents.get('coder');\n"
        "bar.applyEvent({ kind: 'error', specialist: 'coder', session_id: 's_coder', payload: { error: 'x' } });\n"
        "await bar.switchTo('coder');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  running, afterErr: bar.agents.get('coder'),\n"
        "  coderSession: bar.activeSessionId(), focus: bar.focus, calls,\n"
        "}));"
    )
    assert out["running"] == "running"
    assert out["afterErr"] == "failed"
    assert out["coderSession"] == "s_coder"
    assert out["focus"] == "coder"
    assert out["calls"] == [{"action": "switch", "target": "coder"}]


def test_feed_view_filters_turns_and_approvals_by_focused_session() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "let activeSession = 's_main';\n"
        "const approvals = [];\n"
        "const feed = new FeedView(fakeDoc, new FakeEl(), {\n"
        "  bootStarters: () => [], onUserPrompt: () => {},\n"
        "  onRunning: () => {}, onApproval: (a) => approvals.push(a?.id || null),\n"
        "  onSettled: () => {}, activeSession: () => activeSession,\n"
        "});\n"
        "feed.reset();\n"
        "feed.loadTurns([\n"
        "  { task_id: 'tm', session_id: 's_main', specialist: 'main', prompt: 'hi main' },\n"
        "  { task_id: 'tc', session_id: 's_coder', specialist: 'coder', prompt: 'hi coder' },\n"
        "]);\n"
        "const beforeSwitch = {\n"
        "  mainHidden: feed.turns.get('tm').root.classList.contains('hidden'),\n"
        "  coderHidden: feed.turns.get('tc').root.classList.contains('hidden'),\n"
        "};\n"
        "feed.applyEvent({\n"
        "  kind: 'need_decision', task_id: 'tc', session_id: 's_coder',\n"
        "  specialist: 'coder', payload: { approval_id: 'ap_c', text: 'ok?' },\n"
        "});\n"
        "const approvalsOnMain = approvals.filter(Boolean).length;\n"
        "activeSession = 's_coder';\n"
        "feed.applyFilter();\n"
        "const afterSwitch = {\n"
        "  mainHidden: feed.turns.get('tm').root.classList.contains('hidden'),\n"
        "  coderHidden: feed.turns.get('tc').root.classList.contains('hidden'),\n"
        "};\n"
        "process.stdout.write(JSON.stringify({\n"
        "  beforeSwitch, approvalsOnMain, afterSwitch, approvals,\n"
        "}));"
    )
    assert out["beforeSwitch"] == {"mainHidden": False, "coderHidden": True}
    assert out["approvalsOnMain"] == 1
    assert out["afterSwitch"] == {"mainHidden": True, "coderHidden": False}
    assert out["approvals"] == [None, "ap_c"]


def test_composer_slash_agent_triggers_switch_hook() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const switched = [];\n"
        "const composer = new ComposerController(fakeDoc, {\n"
        "  api: async () => ({ ok: true }),\n"
        "  currentThread: () => 'web:t',\n"
        "  notify: () => {}, closePalette: () => {}, openPalette: () => {},\n"
        "  setMobilePage: () => {}, isMobile: () => false, hasTurns: () => false,\n"
        "  newSession: () => {}, applyTheme: () => {}, slashCommands: () => [],\n"
        "  onSlashInput: () => {}, onSettled: () => {}, onSent: () => {},\n"
        "  switchAgent: (s) => switched.push(s),\n"
        "});\n"
        "const handled = composer.trySlashCommand('/agent coder');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  handled, switched, selected: composer.specialist,\n"
        "}));"
    )
    assert out["handled"] is True
    assert out["switched"] == ["coder"]
    assert out["selected"] == "coder"


def test_feed_view_filters_system_lines_by_session() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "let activeSession = 's_main';\n"
        "const feed = new FeedView(fakeDoc, new FakeEl(), {\n"
        "  bootStarters: () => [], onUserPrompt: () => {},\n"
        "  onRunning: () => {}, onApproval: () => {}, onSettled: () => {},\n"
        "  activeSession: () => activeSession,\n"
        "});\n"
        "feed.reset();\n"
        "feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: 'tc', session_id: 's_coder',\n"
        "  specialist: 'coder',\n"
        "  payload: { state: 'steered', text: 'coder note' },\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: 'tm', session_id: 's_main',\n"
        "  specialist: 'main',\n"
        "  payload: { state: 'interrupted', source: 'system' },\n"
        "});\n"
        "const lines = feed.inner.querySelectorAll('.sys-line');\n"
        "const onMain = lines.map((el) => el.classList.contains('hidden'));\n"
        "activeSession = 's_coder';\n"
        "feed.applyFilter();\n"
        "const onCoder = lines.map((el) => el.classList.contains('hidden'));\n"
        "process.stdout.write(JSON.stringify({ count: lines.length, onMain, onCoder }));"
    )
    assert out["count"] == 1
    assert out["onMain"] == [False]
    assert out["onCoder"] == [True]


def test_wiring_steer_uses_returned_task_id_and_scoped_sysline() -> None:
    out = _run_node(
        f"import {{ createComposerHooks }} from '{_STATIC}wiring.js';\n"
        "const calls = [];\n"
        "const app = {\n"
        "  doc: fakeDoc,\n"
        "  feed: {\n"
        "    lastTaskId: 'task_main',\n"
        "    appendUserMessage: (t, id, opts) => calls.push(['user', id, opts]),\n"
        "    appendSystem: (t, sid) => calls.push(['sys', t, sid]),\n"
        "  },\n"
        "  composer: { specialist: 'coder' },\n"
        "  agentBar: { activeSessionId: () => 's_coder' },\n"
        "};\n"
        "const hooks = createComposerHooks(app);\n"
        "hooks.onSent('steer note', true, 'task_coder');\n"
        "process.stdout.write(JSON.stringify(calls));"
    )
    assert out[0][0] == "user"
    assert out[0][1] == "task_coder"
    assert out[0][2]["isSteer"] is True
    assert out[1] == ["sys", "已注入当前运行中的任务", "s_coder"]


def test_r20_web_steps_render_arg_summary_and_tool_outcomes() -> None:
    out = _run_node(
        f"import {{ TurnSteps }} from '{_STATIC}steps.js';\n"
        "const s = new TurnSteps(fakeDoc);\n"
        "s.record({ step: 1, channel: 'tool_call', index: 0, name: 'bash', args_summary: '`pytest -q`' });\n"
        "s.record({ step: 1, tools: [{ index: 0, name: 'bash', args_summary: '`pytest -q`', is_error: false, duration_ms: 230 }] });\n"
        "s.record({ step: 2, status: 'retry', attempt: 2 });\n"
        "s.toggle.onclick();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  toggle: s.toggle.textContent,\n"
        "  row0: s.list.children[0].innerHTML,\n"
        "  row1: s.list.children[1].innerHTML,\n"
        "}));"
    )
    assert "`pytest -q`" in out["row0"]
    assert "✓" in out["row0"] and "0.2s" in out["row0"]
    assert "重试" in out["row1"]


def test_r28_web_approval_renders_brief_and_sends_note() -> None:
    out = _run_node(
        f"import {{ showApprovalUi }} from '{_STATIC}controls.js';\n"
        f"import {{ ThreadActions }} from '{_STATIC}thread_actions.js';\n"
        "const bar = fakeDoc.getElementById('decisionBar');\n"
        "const brief = fakeDoc.getElementById('decisionBrief');\n"
        "const note = fakeDoc.getElementById('decisionNote');\n"
        "bar.classList.add('hidden');\n"
        "showApprovalUi(fakeDoc, { id: 'a1', text: '确认推送？', brief: { scope: 'git_host_push', items: ['git_host_push `nika-bot` → `origin/main`'] } });\n"
        "note.value = '先备份再推';\n"
        "let sent = null;\n"
        "const actions = new ThreadActions(fakeDoc, {\n"
        "  currentThread: () => 'web:t1',\n"
        "  session: { generation: 1 },\n"
        "  api: {},\n"
        "  notify: () => {},\n"
        "  feed: { approvalSeq: 1, approvalId: 'a1', taskIdForApproval: () => 't0', adoptResumedTask: () => {}, clearApproval: () => {} },\n"
        "});\n"
        "actions.runControl = async (body) => { sent = body; return { isCurrent: () => true, data: { ok: true } }; };\n"
        "await actions.decide('approve');\n"
        "process.stdout.write(JSON.stringify({ briefText: brief.textContent, sent }));"
    )
    assert "git_host_push" in out["briefText"]
    assert "origin/main" in out["briefText"]
    assert out["sent"]["text"] == "先备份再推"


def test_r39_web_composer_explains_oversize_upload() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const msgs = [];\n"
        "const c = Object.create(ComposerController.prototype);\n"
        "c.hooks = {\n"
        "  currentThread: () => 'web:t1',\n"
        "  notify: (m) => msgs.push(m),\n"
        "  api: async () => ({ ok: false, status: 413 }),\n"
        "};\n"
        "await c.uploadFile(new File(['x'], 'big.bin'), 'web:t1');\n"
        "process.stdout.write(JSON.stringify(msgs));"
    )
    assert any("32MB" in m or "大小上限" in m for m in out)


def test_r66_web_turn_renders_telemetry_footer() -> None:
    out = _run_node(
        f"import {{ TurnView }} from '{_STATIC}turn_view.js';\n"
        "const v = new TurnView(fakeDoc, new FakeEl(), 't1', {});\n"
        "v.settle({ text: '搞定了', label: 'done', telemetry: '🐾 3.2s · 2 步' });\n"
        "const text = v.telemetryEl ? v.telemetryEl.textContent : '';\n"
        "process.stdout.write(JSON.stringify(text));"
    )
    assert "3.2s" in out


def test_r91_web_expired_attachment_404_keeps_draft() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const msgs = [];\n"
        "const c = Object.create(ComposerController.prototype);\n"
        "c.input = { value: '我的草稿' };\n"
        "c.submitting = new Set();\n"
        "c.uploads = new Map();\n"
        "const old = [{ attachment_id: 'old', filename: 'old.png' }];\n"
        "c.pendingByThread = new Map([['web:t1', old]]);\n"
        "c.drafts = { recordFailure: ({ text }) => text, switchTo: () => '' };\n"
        "c.slash = { execute: () => false };\n"
        "c.hooks = {\n"
        "  currentThread: () => 'web:t1',\n"
        "  notify: (m) => msgs.push(m),\n"
        "  api: async () => ({ ok: false, status: 404, json: async () => ({ error: 'attachment_not_found' }) }),\n"
        "  onSettled: () => {},\n"
        "};\n"
        "c.renderAtts = () => {};\n"
        "c.clearDraftIfUnchanged = () => {};\n"
        "c.specSel = { value: 'main' };\n"
        "c.workspace = '';\n"
        "await c.submit('web:t1', () => true);\n"
        "const remaining = c.attachmentsFor('web:t1').length;\n"
        "process.stdout.write(JSON.stringify({ msgs, remaining }));"
    )
    assert out["remaining"] == 0
    assert any("过期" in m for m in out["msgs"])


def test_r94_web_interrupted_state_renders_resume_button() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "let resumed = 0;\n"
        "const onResume = () => { resumed += 1; };\n"
        "const feed = makeFeedView(FeedView, { onResume });\n"
        "feed.appendUserMessage('hi', 't1');\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 't1', specialist: 'main', seq: 1, payload: { state: 'interrupted', source: 'system' } });\n"
        "const view = feed.turns.get('t1');\n"
        "const btns = view.slot.querySelectorAll('button');\n"
        "if (btns[0]) btns[0].onclick();\n"
        "process.stdout.write(JSON.stringify({ count: btns.length, label: btns[0]?.textContent || '', resumed }));"
    )
    assert out["count"] >= 1 and "续跑" in out["label"]
    assert out["resumed"] == 1


def test_final_i6_web_sync_copy_hides_paths_and_dedups_resume() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.appendUserMessage('hi', 't1');\n"
        "feed.onStateSync({ task_id: 't1', specialist: 'main', payload: { state: 'queued', source: 'web', text: '看附件\\n\\n[Attachments]\\n- file:a1 (a.txt, text/plain, path=/secret/a.txt)' } });\n"
        "feed.onStateSync({ task_id: 't1', specialist: 'main', payload: { state: 'interrupted', source: 'system' } });\n"
        "feed.onStateSync({ task_id: 't1', specialist: 'main', payload: { state: 'interrupted', source: 'system' } });\n"
        "const view = feed.turns.get('t1');\n"
        "const sys = feed.inner.children\n"
        "  .filter((el) => el.className === 'sys-line')\n"
        "  .map((el) => el.textContent);\n"
        "const btns = view.slot.querySelectorAll('button').length;\n"
        "process.stdout.write(JSON.stringify({ sys, btns }));"
    )
    assert all("/secret/a.txt" not in s and "sys:" not in s for s in out["sys"])
    assert out["btns"] == 1


def test_web_model_palette_and_slash_switch() -> None:
    out = _run_node(
        f"import {{ CommandPalette }} from '{_STATIC}palette.js';\n"
        f"import {{ SlashCommandRouter }} from '{_STATIC}slash_commands.js';\n"
        "const overlay = new FakeEl();\n"
        "const input = new FakeEl();\n"
        "const list = new FakeEl();\n"
        "overlay.classList.add('hidden');\n"
        "const switched = [];\n"
        "const pal = new CommandPalette(fakeDoc, { overlay, input, list }, {\n"
        "  getContext: () => ({ specialist: 'main' }),\n"
        "  modelItems: async () => [\n"
        "    { label: '● fast · kimi-k3.1-pro (当前)', hint: 'main', run: () => {} },\n"
        "    { label: '○ k28 · kimi-k2.8-highspeed', hint: 'main', run: () => switched.push('k28') },\n"
        "  ],\n"
        "  refreshThreads: () => {},\n"
        "  commands: () => [], starterItems: () => [], sessionItems: () => [],\n"
        "});\n"
        "pal.open('model');\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const labels = pal.items.map((i) => i.label);\n"
        "if (pal.items[1]) pal.items[1].run();\n"
        "const router = new SlashCommandRouter({}, {\n"
        "  openPalette: (m) => switched.push('palette:' + m),\n"
        "  switchModel: (alias) => switched.push('slash:' + alias),\n"
        "  slashCommands: () => [],\n"
        "});\n"
        "router.execute('/model k28');\n"
        "router.execute('/model');\n"
        "process.stdout.write(JSON.stringify({ labels, switched }));"
    )
    assert any("kimi-k3.1-pro" in s for s in out["labels"])
    assert out["switched"] == ["k28", "slash:k28", "palette:model"]


def test_web_model_settings_controller_and_palette_entry() -> None:
    """Web 模型配置弹窗：拉取网关模型、自动建议别名、保存/设默认/删除。"""
    out = _run_node(
        f"import {{ buildModelPaletteItems }} from '{_STATIC}palette_items.js';\n"
        "import { ModelSettingsController, suggestAlias } from "
        f"'{_STATIC}model_settings.js';\n"
        "const calls = [];\n"
        "const notices = [];\n"
        "let changed = 0;\n"
        "const api = async (url, opt = {}) => {\n"
        "  calls.push((opt.method || 'GET') + ' ' + url + ' ' + (opt.body || ''));\n"
        "  if (url.startsWith('/api/models/remote')) {\n"
        "    return { ok: true, json: async () => ({ ok: true, models: ['kimi-k3', 'deepseek-v4.1-flash'] }) };\n"
        "  }\n"
        "  if (url.startsWith('/api/models?')) {\n"
        "    return { ok: true, json: async () => ({\n"
        "      ok: true, default: 'fast',\n"
        "      providers: [{ name: 'free_tokens', base_url: 'https://gateway.example.com/v1', has_api_key: true }],\n"
        "      models: [{ alias: 'fast', model_id: 'kimi-k3.1-pro', provider: 'free_tokens', vision: true, fallback: '', usable: true }],\n"
        "    }) };\n"
        "  }\n"
        "  return { ok: true, json: async () => ({ ok: true, default: 'fast', providers: [], models: [] }) };\n"
        "};\n"
        "const ctl = new ModelSettingsController(fakeDoc, {}, {\n"
        "  api, notify: (m) => notices.push(m), onChanged: () => { changed += 1; },\n"
        "  getSpecialist: () => 'main',\n"
        "});\n"
        "await ctl.open();\n"
        "const opened = !fakeDoc.getElementById('modelCfgOverlay').classList.contains('hidden');\n"
        "const rowText = fakeDoc.getElementById('modelCfgList').textContent;\n"
        "await ctl.loadRemote();\n"
        "const remoteCount = ctl.remoteModels.length;\n"
        "fakeDoc.getElementById('modelCfgId').value = 'kimi-k3';\n"
        "ctl.onModelIdInput();\n"
        "const autoAlias = fakeDoc.getElementById('modelCfgAlias').value;\n"
        "fakeDoc.getElementById('modelCfgVision').checked = true;\n"
        "await ctl.save();\n"
        "await ctl.setDefault('k3');\n"
        "await ctl.remove('k3');\n"
        "const palCalls = [];\n"
        "const items = buildModelPaletteItems(\n"
        "  { model: 'fast', available: [{ alias: 'fast', model_id: 'kimi-k3.1-pro', vision: true }] },\n"
        "  'coder',\n"
        "  { onSwitch: (a) => palCalls.push('switch:' + a), onConfigure: () => palCalls.push('configure') },\n"
        ");\n"
        "items[items.length - 1].run();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  opened, rowText, remoteCount, autoAlias, calls, notices, changed, palCalls,\n"
        "  s1: suggestAlias('kimi-k3'), s2: suggestAlias('kimi-k3', ['k3']),\n"
        "  s3: suggestAlias('gpt-6.2-sol'),\n"
        "}));"
    )
    assert out["opened"] is True
    assert "kimi-k3.1-pro" in out["rowText"]
    assert out["remoteCount"] == 2
    assert out["autoAlias"] == "k3"
    assert out["s1"] == "k3" and out["s2"] == "k3-2"
    assert out["s3"] == "gpt-6.2-sol"
    assert any(
        c.startswith("PUT /api/models/k3 ") and '"model_id":"kimi-k3"' in c
        for c in out["calls"]
    )
    assert any(
        c.startswith("POST /api/models/default ") and '"alias":"k3"' in c
        for c in out["calls"]
    )
    assert any(c.startswith("DELETE /api/models/k3") for c in out["calls"])
    assert out["changed"] >= 3
    assert out["palCalls"] == ["configure"]


def test_composer_block_cursor_anchored_to_input_wrap() -> None:
    """块光标锚定输入框首行（不随外层 flex 底部对齐下沉），idle 缩进同步。"""
    import re
    from html.parser import HTMLParser

    from tests.support import REPO_ROOT

    static_dir = REPO_ROOT / "src" / "nika" / "web" / "static"

    class _Tree(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.stack: list[tuple[str, dict[str, str]]] = []
            self.parents: dict[str, dict[str, str]] = {}

        def handle_starttag(
            self, tag: str, attrs: list[tuple[str, str | None]]
        ) -> None:
            attr = {k: (v or "") for k, v in attrs}
            node_id = attr.get("id", "")
            if node_id and self.stack:
                self.parents[node_id] = self.stack[-1][1]
            if tag not in ("input", "br", "img", "hr", "meta", "link"):
                self.stack.append((tag, attr))

        def handle_endtag(self, tag: str) -> None:
            for i in range(len(self.stack) - 1, -1, -1):
                if self.stack[i][0] == tag:
                    del self.stack[i:]
                    break

    html = (static_dir / "index.html").read_text(encoding="utf-8")
    tree = _Tree()
    tree.feed(html)
    cursor_parent = tree.parents["blockCursor"]
    input_parent = tree.parents["msgInput"]
    assert cursor_parent is input_parent
    assert "composer-input-wrap" in input_parent.get("class", "")

    css = (static_dir / "styles.css").read_text(encoding="utf-8")
    block_rule = re.search(r"\.block-cursor\s*\{([^}]+)\}", css)
    assert block_rule is not None
    assert "position: absolute" in block_rule.group(1)
    assert re.search(
        r"#msgInput:focus[^{]*\{[^}]*outline:\s*none", css
    ), "textarea must not draw an inner boxy outline inside .composer-box"

    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const composer = makeComposer(ComposerController, {});\n"
        "const wrap = new FakeEl('div');\n"
        "wrap.classList.add('composer-input-wrap');\n"
        "wrap.append(composer.cursor, composer.input);\n"
        "fakeDoc.activeElement = null;\n"
        "composer.setInputValue('');\n"
        "const idle = wrap.classList.contains('is-idle-empty') && "
        "!composer.cursor.classList.contains('hidden');\n"
        "composer.input.focus();\n"
        "composer.updateChrome();\n"
        "const focused = !wrap.classList.contains('is-idle-empty') && "
        "composer.cursor.classList.contains('hidden');\n"
        "fakeDoc.activeElement = null;\n"
        "composer.setInputValue('hi');\n"
        "const typed = !wrap.classList.contains('is-idle-empty') && "
        "composer.cursor.classList.contains('hidden');\n"
        "process.stdout.write(JSON.stringify({ idle, focused, typed }));"
    )
    assert out == {"idle": True, "focused": True, "typed": True}


def test_web_model_suggest_dropdown_anchored_and_keyboard() -> None:
    """网关模型下拉挂在输入框下方（不用原生 datalist），支持过滤与键盘。"""
    from tests.support import REPO_ROOT

    index_path = REPO_ROOT / "src/nika/web/static/index.html"
    html = index_path.read_text(encoding="utf-8")
    assert "<datalist" not in html and 'list="remoteModelList"' not in html
    assert 'id="modelCfgSuggest"' in html

    out = _run_node(
        "import { ModelSettingsController } from "
        f"'{_STATIC}model_settings.js';\n"
        "const remote = [\n"
        "  'kimi-k3', 'gpt-6-sol', 'gpt-6.2-sol', 'gpt-6-luna', 'gpt-5.5'\n"
        "];\n"
        "const api = async (url) => {\n"
        "  if (url.startsWith('/api/models/remote')) {\n"
        "    return { ok: true, json: async () => ({ ok: true, models: remote }) };\n"
        "  }\n"
        "  return { ok: true, json: async () => ({ ok: true, default: 'fast', providers: [{ name: 'p' }], models: [{ alias: 'fast', model_id: 'm', provider: 'p' }] }) };\n"
        "};\n"
        "const ctl = new ModelSettingsController(fakeDoc, {}, { api });\n"
        "await ctl.open();\n"
        "await ctl.openModelPicker('p');\n"
        "ctl.els.advancedDetails.open = true;\n"
        "await ctl.loadRemote();\n"
        "const suggest = ctl.els.suggest;\n"
        "const openAfterLoad = !suggest.classList.contains('hidden');\n"
        "const loadedCount = suggest.children.length;\n"
        "ctl.els.modelId.value = 'gpt-6';\n"
        "ctl.onModelIdInput();\n"
        "const filtered = suggest.children.map((c) => c.dataset.value || c.textContent);\n"
        "const noop = () => {};\n"
        "ctl.handleIdKey({ key: 'ArrowDown', preventDefault: noop });\n"
        "ctl.handleIdKey({ key: 'Enter', preventDefault: noop });\n"
        "const pickedId = ctl.els.modelId.value;\n"
        "const pickedAlias = ctl.els.alias.value;\n"
        "const closedAfterPick = suggest.classList.contains('hidden');\n"
        "ctl.els.modelId.value = 'custom/xyz-1';\n"
        "ctl._aliasTouched = true;\n"
        "ctl.onModelIdInput();\n"
        "const customShown = suggest.textContent.includes('custom/xyz-1');\n"
        "let stopped = false;\n"
        "ctl.els.overlay.listeners.keydown({ key: 'Escape', preventDefault: noop, stopPropagation: () => { stopped = true; } });\n"
        "const esc1DropdownClosed = suggest.classList.contains('hidden');\n"
        "const esc1ModalStillOpen = ctl.isOpen();\n"
        "ctl.els.overlay.listeners.keydown({ key: 'Escape', preventDefault: noop, stopPropagation: noop });\n"
        "const esc2ModalClosed = !ctl.isOpen();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  openAfterLoad, loadedCount, filtered, pickedId, pickedAlias,\n"
        "  closedAfterPick, customShown, stopped, esc1DropdownClosed,\n"
        "  esc1ModalStillOpen, esc2ModalClosed,\n"
        "}));"
    )
    assert out["openAfterLoad"] is True
    assert out["loadedCount"] == 5
    assert out["filtered"] == ["gpt-6-sol", "gpt-6.2-sol", "gpt-6-luna"]
    assert out["pickedId"] == "gpt-6.2-sol"
    assert out["pickedAlias"] == "gpt-6.2-sol"
    assert out["closedAfterPick"] is True
    assert out["customShown"] is True
    assert out["stopped"] is True
    assert out["esc1DropdownClosed"] is True
    assert out["esc1ModalStillOpen"] is True
    assert out["esc2ModalClosed"] is True


def test_web_remote_models_render_visible_section_and_survive_refresh() -> (
    None
):
    """拉取后展示常驻网关模型列表，一键填入，保存后保留且不挡提示。"""
    import re

    from tests.support import REPO_ROOT

    index_path = REPO_ROOT / "src/nika/web/static/index.html"
    html = index_path.read_text(encoding="utf-8")
    status_pos = html.index('id="modelCfgStatus"')
    grid_pos = html.index('class="model-cfg-grid"')
    assert status_pos < grid_pos, "status hint must sit above the dropdown zone"
    assert 'id="modelCfgRemoteSection"' in html
    assert 'id="modelCfgRemoteList"' in html

    out = _run_node(
        "import { ModelSettingsController } from "
        f"'{_STATIC}model_settings.js';\n"
        "let saved = false;\n"
        "const api = async (url, opt = {}) => {\n"
        "  if (url.startsWith('/api/models/remote')) {\n"
        "    return { ok: true, json: async () => ({ ok: true, models: ['kimi-k3', 'gpt-6.2-sol'] }) };\n"
        "  }\n"
        "  if (opt.method === 'PUT') {\n"
        "    saved = true;\n"
        "  }\n"
        "  const models = [{ alias: 'fast', model_id: 'kimi-k3.1-pro', provider: 'p' }];\n"
        "  if (saved) {\n"
        "    models.push({ alias: 'k3', model_id: 'kimi-k3', provider: 'p' });\n"
        "  }\n"
        "  return { ok: true, json: async () => ({ ok: true, default: 'fast', providers: [{ name: 'p' }], models }) };\n"
        "};\n"
        "const ctl = new ModelSettingsController(fakeDoc, {}, { api });\n"
        "await ctl.open();\n"
        "const hiddenBefore = ctl.els.remoteSection.classList.contains('hidden');\n"
        "await ctl.loadRemote();\n"
        "ctl.closeSuggest();\n"
        "const visibleAfterLoad = !ctl.els.remoteSection.classList.contains('hidden');\n"
        "const rowCount = ctl.els.remoteList.children.length;\n"
        "const btnLabel = ctl.els.remoteBtn.textContent;\n"
        "ctl.pickRemote('kimi-k3');\n"
        "await ctl.save();\n"
        "const stillVisibleAfterSave = !ctl.els.remoteSection.classList.contains('hidden');\n"
        "const listTextAfterSave = ctl.els.remoteList.textContent;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  hiddenBefore, visibleAfterLoad, rowCount, btnLabel,\n"
        "  stillVisibleAfterSave, listTextAfterSave,\n"
        "}));"
    )
    assert out["hiddenBefore"] is True
    assert out["visibleAfterLoad"] is True
    assert out["rowCount"] == 2
    assert "30" not in out["btnLabel"] and "2" in out["btnLabel"]
    assert out["stillVisibleAfterSave"] is True
    assert re.search(r"kimi-k3.*已添加", out["listTextAfterSave"])


def test_web_im_settings_scoped_panel_moved_out_of_global_modal() -> None:
    html = (REPO_ROOT / "src/nika/web/static/index.html").read_text(encoding="utf-8")
    assert 'id="imBtn"' not in html
    assert 'id="settingsTabIm"' not in html
    assert 'id="imCfgPanel"' not in html
    out = _run_node(
        f"import {{ ImSettingsController }} from '{_STATIC}im_settings.js';\n"
        f"import {{ switchSettingsTab }} from '{_STATIC}model_settings.js';\n"
        "const calls = [];\n"
        "const notices = [];\n"
        "let saved = null;\n"
        "let cleared = false;\n"
        "const statusPayload = () => ({\n"
        "  ok: true,\n"
        "  settings: {\n"
        "    enabled: true, ws_transport: 'lark_cli_event', owner_open_id: 'ou_owner',\n"
        "    allowlist: ['ou_a'], burst_window_ms: 1500, ...(saved || {}),\n"
        "    home_channel_id: cleared ? '' : (saved?.home_channel_id || 'oc_home'),\n"
        "  },\n"
        "  bridge: { connected: true, mode: 'lark_cli_event', action_card_ready: true },\n"
        "  checks: [{ id: 'bridge_alive', ok: true, detail: 'alive' }],\n"
        "});\n"
        "const api = async (url, opt = {}) => {\n"
        "  calls.push({ url, method: opt.method || 'GET', body: opt.body || '' });\n"
        "  if (url === '/api/im/config') {\n"
        "    const b = JSON.parse(opt.body);\n"
        "    saved = { ...b, home_channel_id: 'oc_home' };\n"
        "    return { ok: true, json: async () => statusPayload() };\n"
        "  }\n"
        "  if (url === '/api/im/home') {\n"
        "    cleared = true;\n"
        "    return { ok: true, json: async () => statusPayload() };\n"
        "  }\n"
        "  return { ok: true, json: async () => statusPayload() };\n"
        "};\n"
        "const summaries = [];\n"
        "const ctl = new ImSettingsController(fakeDoc, {\n"
        "  api, notify: (m) => notices.push(m), onStatus: (s) => summaries.push(s),\n"
        "});\n"
        "const hostA = fakeDoc.createElement('div');\n"
        "const hostB = fakeDoc.createElement('div');\n"
        "ctl.mount(hostA);\n"
        "ctl.mount(hostB);\n"
        "const sameRootMountedOnce = hostB.children[0] === ctl.root && hostA.children.length === 0;\n"
        "const hasGlobalIds = ctl.root.querySelectorAll('[id]').length;\n"
        "await ctl.load();\n"
        "ctl.els.owner.value = 'ou_new';\n"
        "ctl.els.allowlist.value = 'ou_a, ou_b\\nou_c';\n"
        "ctl.els.burstMs.value = '2000';\n"
        "await ctl.save();\n"
        "await ctl.clearHome();\n"
        "switchSettingsTab(fakeDoc, 'skills');\n"
        "const skillsOk = !fakeDoc.getElementById('skillsCfgPanel').classList.contains('hidden')\n"
        "  && fakeDoc.getElementById('modelCfgBody').classList.contains('hidden');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  sameRootMountedOnce, hasGlobalIds, calls, notices, summaries, skillsOk,\n"
        "  clearHidden: ctl.els.homeClearBtn.classList.contains('hidden'),\n"
        "}));"
    )
    assert out["sameRootMountedOnce"] is True
    assert out["hasGlobalIds"] == 0
    assert out["skillsOk"] is True
    assert out["clearHidden"] is True
    assert out["summaries"][-1] == {"enabled": True, "connected": True, "home": ""}
    put = next(c for c in out["calls"] if c["method"] == "PUT")
    assert json.loads(put["body"]) == {
        "enabled": True,
        "ws_transport": "lark_cli_event",
        "owner_open_id": "ou_new",
        "allowlist": ["ou_a", "ou_b", "ou_c"],
        "burst_window_ms": 2000,
    }
    assert any(
        c["method"] == "POST" and c["url"] == "/api/im/home"
        for c in out["calls"]
    )


def test_feed_isolates_turns_by_focused_agent_without_session_id() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "let focus = 'main';\n"
        "const sessions = { main: 'sess_m', eval: '', coder: '' };\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  activeAgent: () => focus,\n"
        "  activeSession: () => sessions[focus] || '',\n"
        "});\n"
        "const visibleIds = () => [...feed.turns.values()]\n"
        "  .filter((v) => !v.root.classList.contains('hidden'))\n"
        "  .map((v) => v.key);\n"
        "feed.applyHistory([\n"
        "  { task_id: 'm1', specialist: 'main', session_id: 'sess_m', prompt: 'q main', status: 'done' },\n"
        "  { task_id: 'e1', specialist: 'eval', session_id: 'sess_e', prompt: 'q eval', status: 'done' },\n"
        "], [\n"
        "  { kind: 'final', task_id: 'm1', specialist: 'main', session_id: 'sess_m', seq: 2, payload: { text: 'a main' } },\n"
        "  { kind: 'final', task_id: 'e1', specialist: 'eval', session_id: 'sess_e', seq: 4, payload: { text: 'a eval' } },\n"
        "]);\n"
        "const mainVisible = visibleIds();\n"
        "focus = 'eval';\n"
        "feed.applyFilter();\n"
        "const evalVisible = visibleIds();\n"
        "focus = 'coder';\n"
        "feed.applyFilter();\n"
        "const unusedVisible = visibleIds();\n"
        "feed.appendUserMessage('hi coder', 'c1', { specialist: 'coder' });\n"
        "const coderAfterSend = visibleIds();\n"
        "focus = 'main';\n"
        "feed.applyFilter();\n"
        "const mainAfterCoderSend = visibleIds();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  mainVisible, evalVisible, unusedVisible, coderAfterSend, mainAfterCoderSend,\n"
        "}));"
    )
    assert out["mainVisible"] == ["m1"]
    assert out["evalVisible"] == ["e1"]
    assert out["unusedVisible"] == []
    assert out["coderAfterSend"] == ["c1"]
    assert out["mainAfterCoderSend"] == ["m1"]


def test_state_sync_switch_does_not_relabel_existing_turn() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.appendUserMessage('main q', 'm1', {\n"
        "  specialist: 'main', sessionId: 'sess_m',\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'final', task_id: 'm1', specialist: 'main', session_id: 'sess_m',\n"
        "  seq: 2, payload: { text: 'main a' },\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: 'm1', session_id: 'sess_m',\n"
        "  specialist: 'eval', seq: 3,\n"
        "  payload: { state: 'switched', specialist: 'eval' },\n"
        "});\n"
        "const afterSync = feed.turns.get('m1').spec;\n"
        "feed.applyEvent({\n"
        "  kind: 'step', task_id: 't2', specialist: 'coder', session_id: 'sess_c',\n"
        "  seq: 4, payload: { step: 1 },\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'step', task_id: 't2', specialist: 'main', session_id: 'sess_m',\n"
        "  seq: 5, payload: { step: 2 },\n"
        "});\n"
        "process.stdout.write(JSON.stringify({\n"
        "  afterSync, reassignedToMain: feed.turns.get('t2').spec,\n"
        "}));"
    )
    assert out["afterSync"] == "main"
    assert out["reassignedToMain"] == "main"


def test_agent_bar_ignores_background_dispatch_focus_steal() -> None:
    out = _run_node(
        f"import {{ AgentBar }} from '{_STATIC}agent_bar.js';\n"
        "globalThis.fetch = async () => ({\n"
        "  ok: true, json: async () => ({ ok: true }),\n"
        "});\n"
        "const bar = new AgentBar(fakeDoc, new FakeEl(), { onFocus: () => {} });\n"
        "bar.threadKey = 'web:t';\n"
        "bar.load({\n"
        "  focus_specialist: 'main',\n"
        "  agents: [\n"
        "    { specialist: 'main', session_id: 'sess_m', status: 'running' },\n"
        "  ],\n"
        "});\n"
        "bar.applyEvent({\n"
        "  kind: 'state_sync', seq: 2,\n"
        "  payload: { state: 'switched', source: 'dispatch', specialist: 'coder' },\n"
        "});\n"
        "const afterDispatch = bar.focus;\n"
        "await bar.switchTo('coder');\n"
        "bar.applyEvent({\n"
        "  kind: 'state_sync', seq: 3,\n"
        "  payload: { state: 'switched', source: 'dispatch_done', specialist: 'main' },\n"
        "});\n"
        "process.stdout.write(JSON.stringify({\n"
        "  afterDispatch, afterDone: bar.focus,\n"
        "}));"
    )
    assert out["afterDispatch"] == "main"
    assert out["afterDone"] == "coder"


def test_root_url_restores_last_opened_thread_instead_of_default() -> None:
    out = _run_node(
        f"import {{ threadFromHash }} from '{_STATIC}controls.js';\n"
        "const saved = new Map([['nika-last-thread', 'web:1700000000123']]);\n"
        "globalThis.localStorage = {\n"
        "  getItem: (k) => saved.get(k) ?? null,\n"
        "  setItem: (k, v) => saved.set(k, v),\n"
        "};\n"
        "globalThis.location = { hash: '' };\n"
        "const restored = threadFromHash();\n"
        "globalThis.location = { hash: '#web%3Aexplicit' };\n"
        "const explicit = threadFromHash();\n"
        "saved.clear();\n"
        "globalThis.location = { hash: '' };\n"
        "const fallback = threadFromHash();\n"
        "process.stdout.write(JSON.stringify({ restored, explicit, fallback }));"
    )
    assert out["restored"] == "web:1700000000123"
    assert out["explicit"] == "web:explicit"
    assert out["fallback"] == "web:default"


def test_archived_thread_shows_unarchive_button_and_posts_unarchive() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadActions }} from '{_STATIC}thread_actions.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "const model = {\n"
        "  byKey: new Map([['web:a', {\n"
        "    thread_key: 'web:a', archived_at: '2026-12-07T00:00:00Z',\n"
        "  }]]),\n"
        "  sourceFilter: '', showArchived: true,\n"
        "  select() {}, titleFor: () => 'a',\n"
        "};\n"
        "const nav = new ThreadNavigator('web:a', {\n"
        "  doc: fakeDoc, model, feed,\n"
        "  sidebar: { renderContainer: () => {} },\n"
        "  session: { open: () => {}, generation: 1 },\n"
        "  composer: { activateThread: () => {} },\n"
        "  palette: { isOpen: () => false }, api: async () => ({}),\n"
        "  setMobilePage: () => {},\n"
        "});\n"
        "nav.syncTitlebar();\n"
        "const label = fakeDoc.getElementById('archBtn').textContent;\n"
        "const bodies = [];\n"
        "const actions = new ThreadActions(fakeDoc, {\n"
        "  closePalette: () => {}, currentThread: () => 'web:a',\n"
        "  session: { generation: 1 },\n"
        "  isCurrentArchived: () => true,\n"
        "  api: async (_url, opt) => {\n"
        "    bodies.push(JSON.parse(opt.body));\n"
        "    return { ok: true, json: async () => ({ ok: true }) };\n"
        "  },\n"
        "  refreshThreads: async () => {}, notify: () => {},\n"
        "});\n"
        "await actions.archiveCurrent();\n"
        "process.stdout.write(JSON.stringify({ label, bodies }));"
    )
    assert out["label"] == "取消归档"
    assert out["bodies"] == [{"action": "unarchive"}]


def test_feed_live_task_started_renders_prompt_and_origin_badge() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "const ev = {\n"
        "  kind: 'task_started', task_id: 'c1', specialist: 'eval',\n"
        "  session_id: 'sess_e', seq: 1,\n"
        "  payload: {\n"
        "    kind: 'dispatch', sender: 'agent', sender_specialist: 'main',\n"
        "    prompt: 'Review the API contract',\n"
        "  },\n"
        "};\n"
        "feed.applyEvent(ev);\n"
        "feed.applyEvent({ ...ev, seq: 2 });\n"
        "const view = feed.turns.get('c1');\n"
        "const lines = view.root.querySelectorAll('.peer-input-line');\n"
        "const userLines = view.root.querySelectorAll('.user-line');\n"
        "const sign = view.root.querySelector('.prompt-sign')?.textContent;\n"
        "feed.applyEvent({\n"
        "  kind: 'agent_report', task_id: 'c1', specialist: 'eval',\n"
        "  session_id: 'sess_e', seq: 3,\n"
        "  payload: { text: 'API looks good' },\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'task_started', task_id: 'c2', specialist: 'top_talent',\n"
        "  session_id: 'sess_t', seq: 4,\n"
        "  payload: {\n"
        "    kind: 'consult', sender: 'consult', sender_specialist: 'main',\n"
        "    prompt: 'Blind review',\n"
        "  },\n"
        "});\n"
        "const consultSign = feed.turns.get('c2')\n"
        "  .root.querySelector('.prompt-sign')?.textContent;\n"
        "feed.applyEvent({\n"
        "  kind: 'task_started', task_id: 'c4', specialist: 'main',\n"
        "  session_id: 'sess_m', seq: 6,\n"
        "  payload: {\n"
        "    kind: 'dispatch', sender: 'peer_reply',\n"
        "    sender_specialist: 'coder', prompt: '[异步回包] done',\n"
        "  },\n"
        "});\n"
        "const replySign = feed.turns.get('c4')\n"
        "  .root.querySelector('.peer-receipt-agent')?.textContent;\n"
        "const replyUserBubble = Boolean(feed.turns.get('c4')\n"
        "  .root.querySelector('.user-line'));\n"
        "feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: 'c3', specialist: 'coder',\n"
        "  session_id: 'sess_c', seq: 5,\n"
        "  payload: { state: 'queued', specialist: 'coder', queue_position: 2 },\n"
        "});\n"
        "const queuedNote = feed.sysLines.map((el) => el.textContent)\n"
        "  .find((t) => t.includes('排队')) || '';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  lineCount: lines.length, userLineCount: userLines.length,\n"
        "  sign, consultSign, replySign, replyUserBubble, queuedNote,\n"
        "  hasTurn: Boolean(view),\n"
        "  bodyText: view.body?.innerHTML || '',\n"
        "  running: feed.activeTasks.has('c1'),\n"
        "}));"
    )
    assert out["hasTurn"] is True
    assert out["lineCount"] == 1
    assert out["userLineCount"] == 0
    assert out["sign"] == "来自 main"
    assert out["consultSign"] == "来自 main · 盲审"
    assert out["replySign"] == "[coder] 回执"
    assert out["replyUserBubble"] is False
    assert out["queuedNote"] == "⏳ 排队 #2：等分身忙完手头的事"
    assert "API looks good" in out["bodyText"]
    assert out["running"] is False


def test_peer_origin_sign_uses_pill_class_not_fixed_avatar() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyEvent({\n"
        "  kind: 'task_started', task_id: 'c1', specialist: 'top_talent',\n"
        "  session_id: 'sess_t', seq: 1,\n"
        "  payload: {\n"
        "    kind: 'consult', sender: 'consult', sender_specialist: 'main',\n"
        "    prompt: 'Blind review',\n"
        "  },\n"
        "});\n"
        "feed.appendUserMessage('normal user text', 'u1', { specialist: 'main' });\n"
        "feed.appendUserMessage('steer text', 'u1', { isSteer: true });\n"
        "const consultSign = feed.turns.get('c1')\n"
        "  .root.querySelector('.prompt-sign');\n"
        "const userLines = feed.turns.get('u1').root.querySelectorAll('.user-line');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  consultText: consultSign.textContent,\n"
        "  consultTitle: consultSign.title || '',\n"
        "  consultIsOrigin: consultSign.classList.contains('prompt-sign-origin'),\n"
        "  userIsOrigin: userLines[0].querySelector('.prompt-sign')\n"
        "    .classList.contains('prompt-sign-origin'),\n"
        "  steerIsOrigin: userLines[1].querySelector('.prompt-sign')\n"
        "    .classList.contains('prompt-sign-origin'),\n"
        "}));"
    )
    assert out["consultText"] == "来自 main · 盲审"
    assert out["consultTitle"] == "来自 main · 盲审"
    assert out["consultIsOrigin"] is True
    assert out["userIsOrigin"] is False
    assert out["steerIsOrigin"] is False
    blank = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.appendUserMessage('peer', 'b1', { specialist: 'main' });\n"
        "const view = feed.turns.get('b1');\n"
        "view.promptRendered = false;\n"
        "view.addUserLine('peer', { origin: '   ' });\n"
        "const sign = view.root.querySelector('.prompt-sign');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  text: sign.textContent,\n"
        "  isOrigin: sign.classList.contains('prompt-sign-origin'),\n"
        "}));"
    )
    assert blank == {"text": "你", "isOrigin": False}
    css = (REPO_ROOT / "src/nika/web/static/styles.css").read_text(encoding="utf-8")
    assert re.search(
        r"\.user-line \.prompt-sign\.prompt-sign-origin\s*\{[^}]*width:\s*auto",
        css,
    )


def test_sidebar_truncates_titles_to_20_chars_and_renames_inline() -> None:
    out = _run_node(
        f"import {{ SidebarView, ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const calls = [];\n"
        "const model = new ThreadListModel();\n"
        "model.setThreads([\n"
        "  {\n"
        "    thread_key: 'web:1', source: 'web',\n"
        "    title: '你的wiki是热加载的吗？里面有没有配置git手段？',\n"
        "    updated_at: '',\n"
        "  },\n"
        "]);\n"
        "const display = model.titleFor('web:1');\n"
        "const view = new SidebarView(fakeDoc, model);\n"
        "const box = new FakeEl();\n"
        "view.renderContainer(box, '', () => {}, {\n"
        "  onRename: async (tk, title) => {\n"
        "    calls.push({ tk, title });\n"
        "    model.setCustomTitle(tk, title);\n"
        "  },\n"
        "});\n"
        "const row = box.children[0];\n"
        "const titleEl = row.querySelector('.th-title');\n"
        "titleEl.ondblclick({ stopPropagation() {} });\n"
        "const input = row.querySelector('.th-rename-input');\n"
        "const maxLen = input?.getAttribute('maxlength');\n"
        "input.value = '发布复盘';\n"
        "await input.onkeydown({ key: 'Enter', preventDefault() {}, stopPropagation() {} });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  display, len: [...display].length, maxLen, calls,\n"
        "  renamed: model.titleFor('web:1'),\n"
        "}));"
    )
    assert out["len"] <= 20
    assert out["display"].endswith("…")
    assert out["maxLen"] == "20"
    assert out["calls"] == [{"tk": "web:1", "title": "发布复盘"}]
    assert out["renamed"] == "发布复盘"


def test_thread_list_css_prevents_horizontal_overflow() -> None:
    from tests.support import REPO_ROOT

    css = (REPO_ROOT / "src/nika/web/static/styles.css").read_text(
        encoding="utf-8"
    )
    list_rule = css.split(".thread-list {", 1)[1].split("}", 1)[0]
    item_rule = css.split(".thread-item {", 1)[1].split("}", 1)[0]
    assert "minmax(0, 1fr)" in list_rule
    assert "min-width: 0" in item_rule


def test_styles_css_braces_are_balanced_outside_comments_and_strings() -> None:
    css = (REPO_ROOT / "src/nika/web/static/styles.css").read_text(encoding="utf-8")
    stripped = re.sub(
        r'/\*.*?\*/|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'',
        "",
        css,
        flags=re.S,
    )
    depth = 0
    for ch in stripped:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            assert depth >= 0, "styles.css has an unmatched closing brace"
    assert depth == 0, f"styles.css has {depth} unclosed '{{' block(s)"

def test_set_running_ui_skips_redundant_dom_attribute_writes() -> None:
    out = _run_node(
        f"import {{ setRunningUi }} from '{_STATIC}controls.js';\n"
        "const send = fakeDoc.getElementById('sendBtn');\n"
        "const stop = fakeDoc.getElementById('stopBtn');\n"
        "const state = fakeDoc.getElementById('runState');\n"
        "let writes = 0;\n"
        "for (const el of [send, stop, state]) {\n"
        "  for (const m of ['add', 'remove', 'toggle']) {\n"
        "    const orig = el.classList[m].bind(el.classList);\n"
        "    el.classList[m] = (...a) => { writes++; return orig(...a); };\n"
        "  }\n"
        "}\n"
        "const origSetAttr = send.setAttribute.bind(send);\n"
        "send.setAttribute = (...a) => { writes++; return origSetAttr(...a); };\n"
        "let title = '';\n"
        "Object.defineProperty(send, 'title', {\n"
        "  get: () => title,\n"
        "  set: (v) => { writes++; title = v; },\n"
        "});\n"
        "setRunningUi(fakeDoc, true, 'main · running');\n"
        "const initialWrites = writes;\n"
        "writes = 0;\n"
        "for (let i = 0; i < 600; i++) {\n"
        "  setRunningUi(fakeDoc, true, 'main · running');\n"
        "}\n"
        "const steadyWrites = writes;\n"
        "writes = 0;\n"
        "setRunningUi(fakeDoc, false, '');\n"
        "const settleWrites = writes;\n"
        "writes = 0;\n"
        "for (let i = 0; i < 100; i++) {\n"
        "  setRunningUi(fakeDoc, false, '');\n"
        "}\n"
        "process.stdout.write(JSON.stringify({\n"
        "  initialWrites, steadyWrites, settleWrites, idleWrites: writes,\n"
        "  title: send.title, aria: send.getAttribute('aria-label'),\n"
        "  stopHidden: stop.classList.contains('hidden'),\n"
        "}));"
    )
    assert out["initialWrites"] > 0
    assert out["steadyWrites"] == 0
    assert out["settleWrites"] > 0
    assert out["idleWrites"] == 0
    assert out["title"] == "发送 (Enter)"
    assert out["aria"] == "发送消息"
    assert out["stopHidden"] is True


def test_slash_definitions_keep_files_and_search_distinct() -> None:
    out = _run_node(
        f"import {{ buildSlashDefinitions }} from '{_STATIC}palette_items.js';\n"
        "const calls = [];\n"
        "const cmds = buildSlashDefinitions({\n"
        "  openPalette: (mode) => calls.push(mode),\n"
        "});\n"
        "const files = cmds.filter((c) => c.cmd === '/files');\n"
        "const search = cmds.filter((c) => c.cmd === '/search');\n"
        "files[0]?.run();\n"
        "search[0]?.run();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  files: files.length, search: search.length, calls,\n"
        "}));"
    )
    assert out["files"] == 1
    assert out["search"] == 1
    assert out["calls"] == ["files", "search"]


def test_composer_retry_reuses_request_id_until_edit_or_success() -> None:
    """PR #94 R1 P2: unchanged failed draft retry must reuse request UUID."""
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const posted = [];\n"
        "let failNext = true;\n"
        "const composer = makeComposer(ComposerController, {\n"
        "  currentThread: () => 'web:retry',\n"
        "});\n"
        "composer.postMessage = async (_tk, body) => {\n"
        "  posted.push(body.client_request_id);\n"
        "  if (failNext) {\n"
        "    failNext = false;\n"
        "    throw new Error('network timeout after commit');\n"
        "  }\n"
        "  return { accepted: true, data: {\n"
        "    task_id: 't1', text: body.text,\n"
        "  } };\n"
        "};\n"
        "composer.input.value = 'same draft';\n"
        "await composer.submit('web:retry', () => true);\n"
        "await composer.submit('web:retry', () => true);\n"
        "const sameRetry = [posted[0], posted[1]];\n"
        "composer.input.value = 'edited draft';\n"
        "failNext = true;\n"
        "await composer.submit('web:retry', () => true);\n"
        "await composer.submit('web:retry', () => true);\n"
        "const editedRetry = [posted[2], posted[3]];\n"
        "composer.input.value = 'next message';\n"
        "await composer.submit('web:retry', () => true);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  posted, sameRetry, editedRetry, afterSuccess: posted[4],\n"
        "}));"
    )
    assert out["sameRetry"][0] == out["sameRetry"][1]
    assert out["editedRetry"][0] == out["editedRetry"][1]
    assert out["editedRetry"][0] != out["sameRetry"][0]
    assert out["afterSuccess"] != out["editedRetry"][0]


def test_command_catalog_is_single_source_for_slash_root_and_router() -> None:
    out = _run_node(
        f"import {{ COMMAND_CATALOG, buildSlashDefinitions, buildRootCommands, getCommandSpec }} from '{_STATIC}palette_items.js';\n"
        + f"import {{ SlashCommandRouter }} from '{_STATIC}slash_commands.js';\n"
        + """
const calls = [];
const actions = {
  newSession: () => calls.push('newSession'),
  startWish: () => calls.push('startWish'),
  startBtw: () => calls.push('startBtw'),
  openSessions: () => calls.push('openSessions'),
  openPalette: (m) => calls.push('palette:' + m),
  focusWorkspace: () => calls.push('focusWorkspace'),
  archiveCurrent: () => calls.push('archiveCurrent'),
  stopCurrent: () => calls.push('stopCurrent'),
  compactContext: () => calls.push('compactContext'),
  openDashboard: () => calls.push('openDashboard'),
  showHelp: () => calls.push('showHelp'),
  togglePlanMode: () => calls.push('togglePlanMode'),
  toggleArchived: () => calls.push('toggleArchived'),
  doLogout: () => calls.push('doLogout'),
};
const defs = buildSlashDefinitions(actions);
const roots = buildRootCommands(
  () => ({ specialist: 'coder', workspace: 'repo', theme: 'amber' }),
  actions,
);
const specs = Object.values(COMMAND_CATALOG || {});
const slashSpecs = specs.filter((s) => s.slashDesc);
const defsMatchCatalog = defs.length === slashSpecs.length && defs.every((d) => {
  const spec = getCommandSpec?.(d.cmd);
  return spec && spec.slashDesc === d.desc;
});
const router = new SlashCommandRouter(
  { setSpecialist() {}, setWorkspace() {}, focusWorkspace() {} },
  { ...actions, slashCommands: () => defs, notify() {}, isMobile: () => false },
);
router.execute('/files');
defs.find((d) => d.cmd === '/files').run();
roots.find((r) => r.label === '查找工作区文件').run();
router.execute('/plan');
roots.find((r) => r.hint === '/plan').run();
router.execute('/dashboard');
defs.find((d) => d.cmd === '/dashboard').run();
roots.find((r) => r.hint === '/dashboard').run();
router.execute('/compact');
defs.find((d) => d.cmd === '/compact').run();
roots.find((r) => r.hint === '/compact').run();
const planDirect = getCommandSpec?.('/plan')?.directHook === true;
const compactDirect = getCommandSpec?.('/compact')?.directHook === true;
const dashDirect = getCommandSpec?.('/dashboard')?.directHook === true;
process.stdout.write(JSON.stringify({
  defsMatchCatalog, planDirect, compactDirect, dashDirect, calls,
}));
"""
    )
    assert out["defsMatchCatalog"] is True
    assert out["planDirect"] is True
    assert out["compactDirect"] is True
    assert out["dashDirect"] is True
    assert out["calls"] == [
        "palette:files",
        "palette:files",
        "palette:files",
        "togglePlanMode",
        "togglePlanMode",
        "openDashboard",
        "openDashboard",
        "openDashboard",
        "compactContext",
        "compactContext",
        "compactContext",
    ]
