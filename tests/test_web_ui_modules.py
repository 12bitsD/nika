"""Behavioral tests driving the bundled Web UI native ES modules in Node."""

from __future__ import annotations

from support import STATIC_URI as _STATIC
from support import run_web_module as _run_node


def test_markdown_escapes_fenced_code_and_renders_blocks() -> None:
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        "const html = renderMarkdown("
        "'### Title\\n\\n```html\\n</code><img src=x onerror=alert(1)>\\n```\\n- item'"
        ");\n"
        "process.stdout.write(JSON.stringify(html));"
    )
    assert "<h3>Title</h3>" in out
    assert "<img" not in out
    assert "&lt;" in out
    assert out.count("<code>") == 1
    assert "<ul>" in out and "<li>item</li>" in out


def test_feed_view_aggregates_argument_deltas_and_settles_steps() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const states = [];\n"
        "const feed = new FeedView(fakeDoc, new FakeEl(), {\n"
        "  bootStarters: () => [], onUserPrompt: () => {},\n"
        "  onRunning: (r, l) => states.push(r ? 'run' : 'idle'),\n"
        "  onApproval: () => {}, onSettled: () => states.push('settled'),\n"
        "});\n"
        "feed.reset();\n"
        "const emit = (kind, payload) => feed.applyEvent({\n"
        "  kind, payload, task_id: 't1', specialist: 'main', seq: 1,\n"
        "});\n"
        "emit('step', { step: 1, status: 'running' });\n"
        "emit('step', { step: 1, channel: 'tool_call', name: 'bash' });\n"
        "for (let i = 0; i < 12; i++) {\n"
        "  emit('step', { step: 1, channel: 'tool_call', name: '' });\n"
        "}\n"
        "emit('step', { step: 2, status: 'running' });\n"
        "const runningLabel = feed.turns.get('t1').stepsToggle.textContent;\n"
        "emit('final', { text: 'done **ok**' });\n"
        "const view = feed.turns.get('t1');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  runningLabel, finalLabel: view.stepsToggle.textContent,\n"
        "  rows: view.stepsList.children.length,\n"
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
        "const feed = new FeedView(fakeDoc, new FakeEl(), {\n"
        "  bootStarters: () => [], onUserPrompt: () => {},\n"
        "  onRunning: () => {}, onApproval: (a) => approvals.push(a?.id || null),\n"
        "  onSettled: () => {},\n"
        "});\n"
        "feed.reset();\n"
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
        "const composer = new ComposerController(fakeDoc, {\n"
        "  api: async () => fail\n"
        "    ? { ok: false, status: 500 }\n"
        "    : { ok: true, json: async () => ({ ok: true, task_id: 't9' }) },\n"
        "  currentThread: () => 'web:t',\n"
        "  notify: (m) => notes.push(m), closePalette: () => {},\n"
        "  openPalette: () => {}, setMobilePage: () => {}, isMobile: () => false,\n"
        "  hasTurns: () => false, newSession: () => {}, applyTheme: () => {},\n"
        "  slashCommands: () => [], onSlashInput: () => {}, onSettled: () => {},\n"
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
        "const model = { threads: [], sourceFilter: '', curThread: '', titleFor: () => 'x' };\n"
        "const nav = new ThreadNavigator('web:a', {\n"
        "  doc: fakeDoc, model,\n"
        "  sidebar: { renderContainer: () => {} },\n"
        "  feed: {\n"
        "    approvalId: '', reset: () => calls.push('feed.reset'),\n"
        "    loadTurns: () => calls.push('feed.turns'),\n"
        "    applyEvent: () => calls.push('feed.ev'),\n"
        "  },\n"
        "  session: {\n"
        "    open: (tk, h) => { handlers = h; calls.push('open:' + tk); },\n"
        "    noteSeq: () => {},\n"
        "  },\n"
        "  composer: { renderAtts: (tk) => calls.push('atts:' + tk) },\n"
        "  palette: { isOpen: () => false, close: () => {} },\n"
        "  agentBar: {\n"
        "    reset: (tk) => calls.push('bar.reset:' + tk),\n"
        "    load: () => calls.push('bar.load'),\n"
        "    applyEvent: () => calls.push('bar.ev'),\n"
        "  },\n"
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
    assert out["srcCount"] == 5
    assert out["cur"] == "web:x" and out["modelCur"] == "web:x"
    assert "bar.reset:web:x" in out["calls"]
    assert "open:web:x" in out["calls"]
    assert "bar.load" in out["calls"] and "feed.turns" in out["calls"]
    assert "bar.ev" in out["calls"] and "feed.ev" in out["calls"]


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
        "  dispatch_mode: 'orchestrate', focus_specialist: 'main',\n"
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
    assert out["approvalsOnMain"] == 0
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
