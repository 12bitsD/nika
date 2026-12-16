"""Regression tests for live progress stopwatches, disconnect/sleep-wake TTFT,
and reconnect history/board reconciliation (zombie turns)."""

from __future__ import annotations

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_phase_stopwatch_resets_across_queued_ttft_tool_ttft() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ TurnSteps }} from '{_STATIC}steps.js';\n"
        f"import {{ setRunningUi }} from '{_STATIC}controls.js';\n"
        "let now = 1000;\n"
        "globalThis.performance = { now: () => now };\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r, l) => setRunningUi(fakeDoc, r, l),\n"
        "});\n"
        "feed.clock = () => now;\n"
        "const state = fakeDoc.getElementById('runState');\n"
        "const emit = (kind, payload, seq) => feed.applyEvent({\n"
        "  kind, task_id: 't1', specialist: 'main', seq, payload,\n"
        "});\n"
        "emit('state_sync', { state: 'queued', queue_position: 2 }, 1);\n"
        "now = 6000;\n"
        "feed.tickStopwatch();\n"
        "const queuedLabel = state.textContent;\n"
        "emit('state_sync', { state: 'running' }, 2);\n"
        "now = 20000;\n"
        "emit('step', { step: 1, status: 'running' }, 3);\n"
        "now = 21500;\n"
        "feed.tickStopwatch();\n"
        "const ttft1Top = state.textContent;\n"
        "const ttft1Step = feed.turns.get('t1').steps.toggle.textContent;\n"
        "now = 40000;\n"
        "emit('step', { step: 1, channel: 'tool_call', name: 'bash' }, 4);\n"
        "now = 42000;\n"
        "feed.tickStopwatch();\n"
        "const toolTop = state.textContent;\n"
        "const toolStep = feed.turns.get('t1').steps.toggle.textContent;\n"
        "now = 50000;\n"
        "emit('step', { step: 1, tools: [{ index: 0, name: 'bash', done: true }] }, 5);\n"
        "now = 60000;\n"
        "emit('step', { step: 2, status: 'running' }, 6);\n"
        "now = 61500;\n"
        "feed.tickStopwatch();\n"
        "const ttft2Top = state.textContent;\n"
        "const ttft2Step = feed.turns.get('t1').steps.toggle.textContent;\n"
        "const steps = new TurnSteps(fakeDoc);\n"
        "now = 1000;\n"
        "steps.notePhase('ttft', now);\n"
        "now = 30000;\n"
        "steps.notePhase('tool', now);\n"
        "const toolPhaseSince = steps.phaseSince;\n"
        "now = 50000;\n"
        "steps.notePhase('ttft', now);\n"
        "const ttftPhaseSince = steps.phaseSince;\n"
        "feed.reset();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  queuedLabel, ttft1Top, ttft1Step, toolTop, toolStep,\n"
        "  ttft2Top, ttft2Step, toolPhaseSince, ttftPhaseSince,\n"
        "}));"
    )
    assert "全局排队 #2 5s…" in out["queuedLabel"]
    assert "等待首字 1s…" in out["ttft1Top"], out["ttft1Top"]
    assert "等待首字 1.5s…" in out["ttft1Step"], out["ttft1Step"]
    assert "执行工具 bash 2s…" in out["toolTop"], out["toolTop"]
    assert "执行工具 bash 2.0s…" in out["toolStep"], out["toolStep"]
    assert "等待首字 1s…" in out["ttft2Top"], out["ttft2Top"]
    assert "等待首字 1.5s…" in out["ttft2Step"], out["ttft2Step"]
    assert out["toolPhaseSince"] == 30000
    assert out["ttftPhaseSince"] == 50000


def test_disconnect_stops_fake_ttft_and_shows_sync_pending() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ setRunningUi }} from '{_STATIC}controls.js';\n"
        "let now = 1000;\n"
        "globalThis.performance = { now: () => now };\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r, l) => setRunningUi(fakeDoc, r, l),\n"
        "});\n"
        "feed.clock = () => now;\n"
        "const state = fakeDoc.getElementById('runState');\n"
        "feed.applyEvent({\n"
        "  kind: 'step', task_id: 't1', specialist: 'main', seq: 1,\n"
        "  payload: { step: 1, status: 'running' },\n"
        "});\n"
        "const view = feed.turns.get('t1');\n"
        "const liveTimer = Boolean(view.waitTimer);\n"
        "feed.setConnectionState('retry');\n"
        "const offlineStepLabel = view.steps.toggle.textContent;\n"
        "const offlineTopLabel = state.textContent;\n"
        "const offlineTimers = Boolean(view.waitTimer || feed.stopwatchTimer);\n"
        "now = 2179600;\n"
        "feed.tickStopwatch();\n"
        "view.waitTick?.();\n"
        "const afterOfflineTickStep = view.steps.toggle.textContent;\n"
        "const afterOfflineTickTop = state.textContent;\n"
        "feed.setConnectionState('live');\n"
        "now = 2181100;\n"
        "feed.tickStopwatch();\n"
        "view.waitTick?.();\n"
        "const reconnectedStep = view.steps.toggle.textContent;\n"
        "const reconnectedTop = state.textContent;\n"
        "feed.reset();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  liveTimer, offlineStepLabel, offlineTopLabel, offlineTimers,\n"
        "  afterOfflineTickStep, afterOfflineTickTop,\n"
        "  reconnectedStep, reconnectedTop,\n"
        "}));"
    )
    assert out["liveTimer"] is True
    assert "连接中断" in out["offlineStepLabel"], out["offlineStepLabel"]
    assert "待同步" in out["offlineStepLabel"] or "待重连同步" in out["offlineStepLabel"]
    assert "等待首字" not in out["offlineStepLabel"]
    assert "连接中断" in out["offlineTopLabel"], out["offlineTopLabel"]
    assert "等待首字" not in out["offlineTopLabel"]
    assert out["offlineTimers"] is False
    assert "2178" not in out["afterOfflineTickStep"]
    assert "2178" not in out["afterOfflineTickTop"]
    assert "等待首字" not in out["afterOfflineTickStep"]
    assert "2178" not in out["reconnectedStep"], out["reconnectedStep"]
    assert "2178" not in out["reconnectedTop"], out["reconnectedTop"]
    assert "等待首字 1s…" in out["reconnectedTop"], out["reconnectedTop"]


def test_sleep_wake_never_counts_background_hours_as_ttft() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ setRunningUi }} from '{_STATIC}controls.js';\n"
        "let now = 5000;\n"
        "globalThis.performance = { now: () => now };\n"
        "fakeDoc.visibilityState = 'visible';\n"
        "fakeDoc.listeners = {};\n"
        "fakeDoc.addEventListener = (t, fn) => { fakeDoc.listeners[t] = fn; };\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r, l) => setRunningUi(fakeDoc, r, l),\n"
        "});\n"
        "feed.clock = () => now;\n"
        "const state = fakeDoc.getElementById('runState');\n"
        "feed.applyEvent({\n"
        "  kind: 'step', task_id: 't1', specialist: 'main', seq: 1,\n"
        "  payload: { step: 1, status: 'running' },\n"
        "});\n"
        "const view = feed.turns.get('t1');\n"
        "// Case A: live tab goes to background for 36 minutes, then wakes.\n"
        "fakeDoc.visibilityState = 'hidden';\n"
        "fakeDoc.listeners.visibilitychange();\n"
        "now += 36 * 60 * 1000;\n"
        "fakeDoc.visibilityState = 'visible';\n"
        "fakeDoc.listeners.visibilitychange();\n"
        "now += 500;\n"
        "feed.tickStopwatch();\n"
        "view.waitTick?.();\n"
        "const wakeLiveStep = view.steps.toggle.textContent;\n"
        "const wakeLiveTop = state.textContent;\n"
        "feed.reset();\n"
        "process.stdout.write(JSON.stringify({ wakeLiveStep, wakeLiveTop }));"
    )
    assert "2178" not in out["wakeLiveStep"], out["wakeLiveStep"]
    assert "2178" not in out["wakeLiveTop"], out["wakeLiveTop"]
    assert "等待首字 0.5s…" in out["wakeLiveStep"], out["wakeLiveStep"]
    assert "等待首字 0s…" in out["wakeLiveTop"], out["wakeLiveTop"]


def test_sleep_wake_while_offline_shows_sync_pending_not_fake_ttft() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ setRunningUi }} from '{_STATIC}controls.js';\n"
        "let now = 5000;\n"
        "globalThis.performance = { now: () => now };\n"
        "fakeDoc.visibilityState = 'visible';\n"
        "fakeDoc.listeners = {};\n"
        "fakeDoc.addEventListener = (t, fn) => { fakeDoc.listeners[t] = fn; };\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r, l) => setRunningUi(fakeDoc, r, l),\n"
        "});\n"
        "feed.clock = () => now;\n"
        "const state = fakeDoc.getElementById('runState');\n"
        "feed.applyEvent({\n"
        "  kind: 'step', task_id: 't1', specialist: 'main', seq: 1,\n"
        "  payload: { step: 1, status: 'running' },\n"
        "});\n"
        "const view = feed.turns.get('t1');\n"
        "fakeDoc.visibilityState = 'hidden';\n"
        "fakeDoc.listeners.visibilitychange();\n"
        "feed.setConnectionState('offline');\n"
        "now += 36 * 60 * 1000;\n"
        "fakeDoc.visibilityState = 'visible';\n"
        "fakeDoc.listeners.visibilitychange();\n"
        "feed.tickStopwatch();\n"
        "view.waitTick?.();\n"
        "const wakeOfflineStep = view.steps.toggle.textContent;\n"
        "const wakeOfflineTop = state.textContent;\n"
        "feed.reset();\n"
        "process.stdout.write(JSON.stringify({ wakeOfflineStep, wakeOfflineTop }));"
    )
    assert "2178" not in out["wakeOfflineStep"], out["wakeOfflineStep"]
    assert "2178" not in out["wakeOfflineTop"], out["wakeOfflineTop"]
    assert "连接中断" in out["wakeOfflineStep"], out["wakeOfflineStep"]
    assert "连接中断" in out["wakeOfflineTop"], out["wakeOfflineTop"]


def test_reconnect_reconcile_settles_zombies_and_board_keeping_reading_scroll() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ AgentBar }} from '{_STATIC}agent_bar.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        f"import {{ setRunningUi }} from '{_STATIC}controls.js';\n"
        "const feedEl = fakeDoc.getElementById('feed');\n"
        "feedEl.clientHeight = 400;\n"
        "feedEl.scrollHeight = 3000;\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  currentThread: () => 'web:z',\n"
        "  onRunning: (r, l) => setRunningUi(fakeDoc, r, l),\n"
        "}, feedEl);\n"
        "const bar = new AgentBar(fakeDoc, new FakeEl(), { onFocus() {} });\n"
        "bar.reset('web:z');\n"
        "const model = new ThreadListModel();\n"
        "const reconcilePayload = {\n"
        "  latest_seq: 10,\n"
        "  activity_seq: 10,\n"
        "  turns: [\n"
        "    { task_id: 't_z', specialist: 'main', session_id: 's1', kind: 'ingress',\n"
        "      prompt: 'old task', status: 'interrupted', first_seq: 1, last_seq: 5,\n"
        "      completed_at: '2026-12-17T03:13:35Z' },\n"
        "    { task_id: 't_resumed', specialist: 'main', session_id: 's1', kind: 'ingress',\n"
        "      prompt: 'old task', status: 'done', first_seq: 6, last_seq: 8,\n"
        "      completed_at: '2026-12-17T03:14:17Z' },\n"
        "    { task_id: 'd_z', specialist: 'coder', session_id: 'sc', kind: 'dispatch',\n"
        "      sender: 'agent', sender_specialist: 'main', status: 'done',\n"
        "      report_status: 'done', summary_preview: 'audit done',\n"
        "      first_seq: 3, last_seq: 10, started_at: '2026-12-17T03:00:00Z',\n"
        "      completed_at: '2026-12-17T03:14:00Z',\n"
        "      dispatch: { goal: 'audit', files: [], mode: 'async' } },\n"
        "  ],\n"
        "  events: [\n"
        "    { kind: 'state_sync', task_id: 't_z', specialist: 'main', session_id: 's1',\n"
        "      seq: 5, payload: { state: 'interrupted' } },\n"
        "    { kind: 'task_started', task_id: 't_resumed', specialist: 'main', session_id: 's1',\n"
        "      seq: 6, payload: { prompt: 'old task', status: 'running', kind: 'ingress' } },\n"
        "    { kind: 'final', task_id: 't_resumed', specialist: 'main', session_id: 's1',\n"
        "      seq: 8, payload: { text: 'resumed final answer' } },\n"
        "    { kind: 'agent_report', task_id: 'd_z', specialist: 'coder', session_id: 'sc',\n"
        "      seq: 10, payload: { text: 'audit done', report_status: 'done' } },\n"
        "  ],\n"
        "  agents: [\n"
        "    { specialist: 'main', session_id: 's1', status: 'idle' },\n"
        "    { specialist: 'coder', session_id: 'sc', status: 'done' },\n"
        "  ],\n"
        "  dispatch_tasks: [],\n"
        "};\n"
        "let historyCalls = 0;\n"
        "const api = async (url) => {\n"
        "  if (url.includes('agents_only=1')) {\n"
        "    return { ok: true, json: async () => ({\n"
        "      agents: reconcilePayload.agents, activity_seq: 10,\n"
        "    }) };\n"
        "  }\n"
        "  if (url.includes('/history')) {\n"
        "    historyCalls += 1;\n"
        "    return { ok: true, json: async () => reconcilePayload };\n"
        "  }\n"
        "  return { ok: true, json: async () => ({}) };\n"
        "};\n"
        "const session = { noteSeq() {}, threadKey: 'web:z' };\n"
        "const nav = new ThreadNavigator('web:z', {\n"
        "  doc: fakeDoc, model, api, feed, session, agentBar: bar,\n"
        "  sidebar: { renderContainer() {} },\n"
        "});\n"
        "feed.applyHistory([\n"
        "  { task_id: 't_z', specialist: 'main', session_id: 's1', kind: 'ingress',\n"
        "    prompt: 'old task', status: 'running', first_seq: 1, last_seq: 2 },\n"
        "  { task_id: 'd_z', specialist: 'coder', session_id: 'sc', kind: 'dispatch',\n"
        "    sender: 'agent', sender_specialist: 'main', status: 'running',\n"
        "    first_seq: 3, last_seq: 3, started_at: '2026-12-17T03:00:00Z',\n"
        "    dispatch: { goal: 'audit', files: [], mode: 'async' } },\n"
        "], [\n"
        "  { kind: 'step', task_id: 't_z', specialist: 'main', session_id: 's1',\n"
        "    seq: 2, payload: { step: 1, status: 'running' } },\n"
        "]);\n"
        "const zombieBefore = !feed.turns.get('t_z').terminal;\n"
        "const boardBefore = feed.board.items.get('d_z')?.status;\n"
        "feed.scroller.unpin();\n"
        "feedEl.scrollTop = 345;\n"
        "let resets = 0;\n"
        "const origReset = feed.reset.bind(feed);\n"
        "feed.reset = () => { resets += 1; origReset(); };\n"
        "let bottomScrolls = 0;\n"
        "feed.scroller.scrollToBottom = () => { bottomScrolls += 1; };\n"
        "const handlers = nav.sessionHandlers();\n"
        "handlers.onConnState('live');\n"
        "handlers.onConnState('retry…');\n"
        "const stepWhileOffline = feed.turns.get('t_z').steps.toggle.textContent;\n"
        "handlers.onConnState('live');\n"
        "handlers.onConnState('live');\n"
        "await new Promise((r) => setTimeout(r, 400));\n"
        "const zView = feed.turns.get('t_z');\n"
        "const rView = feed.turns.get('t_resumed');\n"
        "const snap = {\n"
        "  zombieBefore, boardBefore, stepWhileOffline,\n"
        "  resets, bottomScrolls, scrollTop: feedEl.scrollTop,\n"
        "  pinned: feed.scroller.pinned,\n"
        "  zombieTerminal: zView.terminal,\n"
        "  zombieStepsSettled: zView.steps.settled,\n"
        "  zombieTimer: Boolean(zView.waitTimer || feed.stopwatchTimer),\n"
        "  activeCount: feed.activeTasks.size,\n"
        "  resumedTerminal: Boolean(rView?.terminal),\n"
        "  resumedText: rView?.composeText() || '',\n"
        "  boardAfter: feed.board.items.get('d_z')?.status || '',\n"
        "  runState: fakeDoc.getElementById('runState').textContent,\n"
        "  historyCalls,\n"
        "};\n"
        "feed.reset();\n"
        "process.stdout.write(JSON.stringify(snap));"
    )
    assert out["zombieBefore"] is True
    assert out["boardBefore"] == "running"
    assert "连接中断" in out["stepWhileOffline"]
    assert out["resets"] == 0
    assert out["bottomScrolls"] == 0
    assert out["scrollTop"] == 345
    assert out["pinned"] is False
    assert out["zombieTerminal"] is True
    assert out["zombieStepsSettled"] is True
    assert out["zombieTimer"] is False
    assert out["activeCount"] == 0
    assert out["resumedTerminal"] is True
    assert "resumed final answer" in out["resumedText"]
    assert out["boardAfter"] == "done", out["boardAfter"]
    assert out["runState"] == ""
    assert out["historyCalls"] == 1


def test_wake_after_long_background_triggers_reconcile_once_live() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyHistory([\n"
        "  { task_id: 't1', specialist: 'main', kind: 'ingress', prompt: 'hi',\n"
        "    status: 'running', first_seq: 1, last_seq: 1 },\n"
        "], []);\n"
        "const model = new ThreadListModel();\n"
        "let historyCalls = 0;\n"
        "const api = async (url) => {\n"
        "  if (url.includes('/history')) {\n"
        "    historyCalls += 1;\n"
        "    return { ok: true, json: async () => ({\n"
        "      latest_seq: 2,\n"
        "      turns: [{ task_id: 't1', specialist: 'main', kind: 'ingress',\n"
        "        prompt: 'hi', status: 'done', first_seq: 1, last_seq: 2 }],\n"
        "      events: [{ kind: 'final', task_id: 't1', specialist: 'main', seq: 2,\n"
        "        payload: { text: 'done while away' } }],\n"
        "      agents: [], dispatch_tasks: [],\n"
        "    }) };\n"
        "  }\n"
        "  return { ok: true, json: async () => ({}) };\n"
        "};\n"
        "const nav = new ThreadNavigator('web:w', {\n"
        "  doc: fakeDoc, model, api, feed,\n"
        "  session: { noteSeq() {}, threadKey: 'web:w' },\n"
        "  sidebar: { renderContainer() {} },\n"
        "});\n"
        "const handlers = nav.sessionHandlers();\n"
        "handlers.onConnState('live');\n"
        "nav.refreshActivity = async () => {};\n"
        "const realNow = Date.now();\n"
        "let wall = realNow;\n"
        "Date.now = () => wall;\n"
        "fakeDoc.visibilityState = 'hidden';\n"
        "nav.handleVisibility();\n"
        "handlers.onConnState('retry…');\n"
        "wall += 36 * 60 * 1000;\n"
        "fakeDoc.visibilityState = 'visible';\n"
        "nav.handleVisibility();\n"
        "// Still offline at wake: no premature history fetch until SSE is live.\n"
        "const callsBeforeLive = historyCalls;\n"
        "handlers.onConnState('live');\n"
        "await new Promise((r) => setTimeout(r, 400));\n"
        "const terminal = feed.turns.get('t1').terminal;\n"
        "Date.now = () => realNow;\n"
        "feed.reset();\n"
        "process.stdout.write(JSON.stringify({ callsBeforeLive, historyCalls, terminal }));"
    )
    assert out["callsBeforeLive"] == 0
    assert out["historyCalls"] == 1
    assert out["terminal"] is True


def test_reconcile_compacted_delta_does_not_duplicate_inflight_stream() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView, { currentThread: () => 'web:d' });\n"
        "feed.applyHistory([], []);\n"
        "feed.applyEvent({\n"
        "  kind: 'step', task_id: 't1', specialist: 'main', seq: 18,\n"
        "  payload: { step: 1, status: 'running' },\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'text_delta', task_id: 't1', specialist: 'main', seq: 20,\n"
        "  payload: { step: 1, delta: 'Hello' },\n"
        "});\n"
        "// /history compacts seq 19..22 into a single delta stamped seq=22.\n"
        "feed.reconcileHistory({\n"
        "  latest_seq: 22,\n"
        "  turns: [{ task_id: 't1', specialist: 'main', kind: 'ingress',\n"
        "    prompt: 'hi', status: 'running', first_seq: 17, last_seq: 22 }],\n"
        "  events: [\n"
        "    { kind: 'text_delta', task_id: 't1', specialist: 'main', seq: 22,\n"
        "      payload: { step: 1, delta: 'Hello world' } },\n"
        "  ],\n"
        "});\n"
        "const afterReconcile = feed.turns.get('t1').composeText();\n"
        "// Second reconcile with the same snapshot must also be idempotent.\n"
        "feed.reconcileHistory({\n"
        "  latest_seq: 22,\n"
        "  turns: [{ task_id: 't1', specialist: 'main', kind: 'ingress',\n"
        "    prompt: 'hi', status: 'running', first_seq: 17, last_seq: 22 }],\n"
        "  events: [\n"
        "    { kind: 'text_delta', task_id: 't1', specialist: 'main', seq: 22,\n"
        "      payload: { step: 1, delta: 'Hello world' } },\n"
        "  ],\n"
        "});\n"
        "const afterSecond = feed.turns.get('t1').composeText();\n"
        "feed.reset();\n"
        "process.stdout.write(JSON.stringify({ afterReconcile, afterSecond }));"
    )
    assert out["afterReconcile"] == "Hello world"
    assert out["afterSecond"] == "Hello world"


def test_tool_settle_exits_tool_phase_and_stops_tool_stopwatch() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ setRunningUi }} from '{_STATIC}controls.js';\n"
        "let now = 1000;\n"
        "globalThis.performance = { now: () => now };\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r, l) => setRunningUi(fakeDoc, r, l),\n"
        "});\n"
        "feed.clock = () => now;\n"
        "const state = fakeDoc.getElementById('runState');\n"
        "feed.applyEvent({\n"
        "  kind: 'step', task_id: 't1', specialist: 'main', seq: 1,\n"
        "  payload: { step: 1, channel: 'tool_call', name: 'bash' },\n"
        "});\n"
        "now = 4000;\n"
        "feed.tickStopwatch();\n"
        "const duringTool = state.textContent;\n"
        "feed.applyEvent({\n"
        "  kind: 'step', task_id: 't1', specialist: 'main', seq: 2,\n"
        "  payload: { step: 1, tools: [{ index: 0, name: 'bash', done: true }] },\n"
        "});\n"
        "const afterSettle = state.textContent;\n"
        "const phaseAfter = feed.taskProgress.get('t1')?.phase;\n"
        "const timerAfter = Boolean(feed.stopwatchTimer);\n"
        "feed.reset();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  duringTool, afterSettle, phaseAfter, timerAfter,\n"
        "}));"
    )
    assert "执行工具 bash 3s…" in out["duringTool"]
    assert out["afterSettle"] == "main · 运行中"
    assert out["phaseAfter"] == "running"
    assert out["timerAfter"] is False


def test_reconcile_epoch_change_routes_to_full_reload() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        f"import {{ threadStore }} from '{_STATIC}thread_store.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyHistory([], []);\n"
        "const model = new ThreadListModel();\n"
        "threadStore.epoch = 'epoch-old';\n"
        "const nav = new ThreadNavigator('web:e', {\n"
        "  doc: fakeDoc, model, feed,\n"
        "  api: async () => ({ ok: true, json: async () => ({\n"
        "    epoch: 'epoch-new', turns: [], events: [], agents: [],\n"
        "  }) }),\n"
        "  session: { noteSeq() {}, threadKey: 'web:e' },\n"
        "  sidebar: { renderContainer() {} },\n"
        "});\n"
        "const calls = [];\n"
        "nav.refresh = async () => { calls.push('refresh'); };\n"
        "nav.reloadCurrent = async () => { calls.push('reload'); };\n"
        "feed.reconcileHistory = () => { calls.push('inplace'); };\n"
        "nav.connLive = true;\n"
        "await nav.reconcileHistory();\n"
        "feed.reset();\n"
        "process.stdout.write(JSON.stringify({ calls }));"
    )
    assert out["calls"] == ["refresh", "reload"]


def test_reconcile_restores_missed_approval_bar_and_clears_revoked_one() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ showApprovalUi }} from '{_STATIC}controls.js';\n"
        "const approvals = [];\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  currentThread: () => 'web:ap',\n"
        "  onApproval: (ap) => { approvals.push(ap ? ap.id : null); showApprovalUi(fakeDoc, ap); },\n"
        "});\n"
        "feed.applyHistory([\n"
        "  { task_id: 't_ap', specialist: 'main', kind: 'ingress', prompt: 'deploy?',\n"
        "    status: 'running', first_seq: 1, last_seq: 1 },\n"
        "], []);\n"
        "feed.setConnectionState('offline');\n"
        "// Missed need_decision while offline; /history backfills it.\n"
        "feed.reconcileHistory({\n"
        "  latest_seq: 3,\n"
        "  turns: [{ task_id: 't_ap', specialist: 'main', kind: 'ingress', prompt: 'deploy?',\n"
        "    status: 'need_decision', first_seq: 1, last_seq: 3 }],\n"
        "  events: [{ kind: 'need_decision', task_id: 't_ap', specialist: 'main', seq: 3,\n"
        "    payload: { approval_id: 'ap1', text: '确认部署到生产环境吗？' } }],\n"
        "});\n"
        "const barShownAfterMiss = !fakeDoc.getElementById('decisionBar').classList.contains('hidden');\n"
        "const approvalAfterMiss = approvals[approvals.length - 1] || null;\n"
        "// Approved elsewhere while offline again; reconcile must clear the stale bar.\n"
        "feed.setConnectionState('offline');\n"
        "feed.reconcileHistory({\n"
        "  latest_seq: 6,\n"
        "  turns: [{ task_id: 't_ap', specialist: 'main', kind: 'ingress', prompt: 'deploy?',\n"
        "    status: 'done', first_seq: 1, last_seq: 6 }],\n"
        "  events: [\n"
        "    { kind: 'state_sync', task_id: 't_ap', specialist: 'main', seq: 4,\n"
        "      payload: { state: 'decided', decision: 'approve', approval_id: 'ap1' } },\n"
        "    { kind: 'final', task_id: 't_ap', specialist: 'main', seq: 6,\n"
        "      payload: { text: 'deployed' } },\n"
        "  ],\n"
        "});\n"
        "const barHiddenAfterClear = fakeDoc.getElementById('decisionBar').classList.contains('hidden');\n"
        "const approvalAfterClear = approvals[approvals.length - 1];\n"
        "feed.reset();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  barShownAfterMiss, approvalAfterMiss, barHiddenAfterClear, approvalAfterClear, approvals,\n"
        "}));"
    )
    assert out["barShownAfterMiss"] is True, out
    assert out["approvalAfterMiss"] == "ap1", out
    assert out["barHiddenAfterClear"] is True, out
    assert out["approvalAfterClear"] is None, out


def test_tool_start_snapshot_keeps_tool_stopwatch_until_result_frame() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ setRunningUi }} from '{_STATIC}controls.js';\n"
        "let now = 1000;\n"
        "globalThis.performance = { now: () => now };\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r, l) => setRunningUi(fakeDoc, r, l),\n"
        "});\n"
        "feed.clock = () => now;\n"
        "const state = fakeDoc.getElementById('runState');\n"
        "// Backend events.py:894 tool-start snapshot frame has NO done field.\n"
        "feed.applyEvent({\n"
        "  kind: 'step', task_id: 't1', specialist: 'main', seq: 1,\n"
        "  payload: { step: 1, tools: [{ index: 0, name: 'bash', args_summary: 'pytest -q' }] },\n"
        "});\n"
        "const phaseAtStart = feed.taskProgress.get('t1')?.phase;\n"
        "const topAtStart = state.textContent;\n"
        "now = 3000;\n"
        "feed.tickStopwatch();\n"
        "const topDuringTool = state.textContent;\n"
        "const stepDuringTool = feed.turns.get('t1').steps.toggle.textContent;\n"
        "const timerDuringTool = Boolean(feed.stopwatchTimer);\n"
        "// Tool result frame (events.py:167-180) carries done: true.\n"
        "feed.applyEvent({\n"
        "  kind: 'step', task_id: 't1', specialist: 'main', seq: 2,\n"
        "  payload: { step: 1, tools: [{ index: 0, name: 'bash', args_summary: 'pytest -q',\n"
        "    done: true, is_error: false, duration_ms: 1950 }] },\n"
        "});\n"
        "const phaseAtDone = feed.taskProgress.get('t1')?.phase;\n"
        "const topAtDone = state.textContent;\n"
        "const timerAtDone = Boolean(feed.stopwatchTimer);\n"
        "feed.reset();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  phaseAtStart, topAtStart, topDuringTool, stepDuringTool, timerDuringTool,\n"
        "  phaseAtDone, topAtDone, timerAtDone,\n"
        "}));"
    )
    assert out["phaseAtStart"] == "tool", out
    assert "执行工具 bash" in out["topAtStart"], out
    assert "执行工具 bash 2s…" in out["topDuringTool"], out
    assert "执行工具 bash 2.0s…" in out["stepDuringTool"], out
    assert out["timerDuringTool"] is True
    assert out["phaseAtDone"] == "running", out
    assert out["topAtDone"] == "main · 运行中", out
    assert out["timerAtDone"] is False


def test_offline_history_load_marks_new_turn_steps_sync_pending() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.setConnectionState('offline');\n"
        "feed.applyHistory([\n"
        "  { task_id: 't1', specialist: 'main', kind: 'ingress', prompt: 'hi',\n"
        "    status: 'running', first_seq: 1, last_seq: 2 },\n"
        "], [\n"
        "  { kind: 'step', task_id: 't1', specialist: 'main', seq: 2,\n"
        "    payload: { step: 1, status: 'running' } },\n"
        "]);\n"
        "const stepLabel = feed.turns.get('t1').steps.toggle.textContent;\n"
        "const view = feed.turns.get('t1');\n"
        "feed.applyEvent({\n"
        "  kind: 'step', task_id: 't2', specialist: 'coder', seq: 3,\n"
        "  payload: { step: 1, status: 'running' },\n"
        "});\n"
        "const liveCreatedOfflineLabel = feed.turns.get('t2').steps.toggle.textContent;\n"
        "const timersActive = Boolean(view.waitTimer || feed.turns.get('t2').waitTimer);\n"
        "feed.reset();\n"
        "process.stdout.write(JSON.stringify({ stepLabel, liveCreatedOfflineLabel, timersActive }));"
    )
    assert "连接中断" in out["stepLabel"], out
    assert "连接中断" in out["liveCreatedOfflineLabel"], out
    assert out["timersActive"] is False
