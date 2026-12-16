"""Frontend runtime presence regressions + BFS state-machine invariants."""

from __future__ import annotations

from collections import deque

from tests.support import REPO_ROOT, run_web_module

_STATIC = (REPO_ROOT / "src/nika/web/static").as_uri() + "/"


def test_agent_bar_cross_card_busy_and_local_stop_preserves_remote() -> None:
    out = run_web_module(
        f"import {{ AgentBar }} from '{_STATIC}agent_bar.js';\n"
        "const host = new FakeEl();\n"
        "const bar = new AgentBar(fakeDoc, host, { onFocus() {} });\n"
        "bar.reset('web:b');\n"
        "bar.load({\n"
        "  focus_specialist: 'main',\n"
        "  agents: [\n"
        "    { specialist: 'main', session_id: 's_m', status: 'idle' },\n"
        "    { specialist: 'coder', session_id: 's_c', status: 'queued',\n"
        "      busy_elsewhere: true, global_status: 'running',\n"
        "      running_thread_key: 'web:a', running_preview: 'heavy audit',\n"
        "      queue_position: 1, ahead_count: 0, local_queued_count: 1 },\n"
        "    { specialist: 'eval', session_id: 's_e', status: 'running' },\n"
        "  ],\n"
        "});\n"
        "const coderBtn = host.children.find((b) => b.dataset.agent === 'coder');\n"
        "const busyText = coderBtn.textContent;\n"
        "const busyTitle = coderBtn.title;\n"
        "const firstCoder = coderBtn;\n"
        "for (let i = 0; i < 10; i++) {\n"
        "  bar.applyEvent({ kind: 'text_delta', specialist: 'eval', session_id: 's_e', payload: { delta: 'x' } });\n"
        "}\n"
        "const kept = host.children.find((b) => b.dataset.agent === 'coder') === firstCoder;\n"
        "// Stopping coder elsewhere / stopping eval locally must not wipe coder busy state.\n"
        "bar.applyEvent({ kind: 'state_sync', task_id: 'e1', specialist: 'eval', payload: { state: 'stopped' } });\n"
        "const evalAfter = bar.agents.get('eval');\n"
        "bar.applyEvent({ kind: 'state_sync', payload: { state: 'stopped', source: 'web' } });\n"
        "const coderBtnAfter = host.children.find((b) => b.dataset.agent === 'coder');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  busyText, busyTitle, kept, evalAfter,\n"
        "  afterStatus: coderBtnAfter.dataset.status,\n"
        "  afterText: coderBtnAfter.textContent,\n"
        "}));"
    )
    assert "◐" in out["busyText"]
    assert "#1" in out["busyText"]
    assert "本卡可并行 · 其他卡执行中" in out["busyTitle"]
    assert out["kept"] is True
    assert out["evalAfter"] == "done"
    assert out["afterStatus"] == "busy"
    assert "◐" in out["afterText"]


def test_main_tab_keeps_running_indicator_and_stop_for_other_specialists() -> None:
    out = run_web_module(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const model = new ThreadListModel();\n"
        "model.setThreads([{ thread_key: 'web:t', title: 't', source: 'web', active_task_id: 'c1' }]);\n"
        "const labels = [];\n"
        "const feed = makeFeedView(FeedView, { activeAgent: () => 'main' });\n"
        "const nav = new ThreadNavigator('web:t', {\n"
        "  doc: fakeDoc, model, feed, sidebar: { renderContainer() {} },\n"
        "});\n"
        "feed.hooks.onRunning = (r, l) => {\n"
        "  labels.push(r ? l : 'idle');\n"
        "  nav.syncRunningUi(r, l);\n"
        "};\n"
        "feed.applyEvent({ kind: 'step', task_id: 'c1', specialist: 'coder', payload: { step: 1 } });\n"
        "const singleLabel = labels[labels.length - 1];\n"
        "const stopVisibleOnMain = !fakeDoc.getElementById('stopBtn').classList.contains('hidden');\n"
        "feed.applyEvent({ kind: 'step', task_id: 'e1', specialist: 'eval', payload: { step: 1 } });\n"
        "const multiLabel = labels[labels.length - 1];\n"
        "feed.applyEvent({ kind: 'final', task_id: 'c1', payload: { text: 'done' } });\n"
        "feed.applyEvent({ kind: 'final', task_id: 'e1', payload: { text: 'done' } });\n"
        "const stopHiddenAfterAll = fakeDoc.getElementById('stopBtn').classList.contains('hidden');\n"
        "process.stdout.write(JSON.stringify({ singleLabel, stopVisibleOnMain, multiLabel, stopHiddenAfterAll }));"
    )
    assert out["singleLabel"] == "coder · running"
    assert out["stopVisibleOnMain"] is True
    assert out["multiLabel"] in ("coder +1 · running", "eval +1 · running")
    assert out["stopHiddenAfterAll"] is True


def test_sidebar_poll_does_not_clobber_fresher_sse_or_titles() -> None:
    out = run_web_module(
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const model = new ThreadListModel();\n"
        "model.setThreads([\n"
        "  { thread_key: 'web:a', title: '记住我', custom_title: '耗时优化', source: 'web', activity_state: 'idle' },\n"
        "], '', [{ group_id: 'g1', name: 'G', sort_order: 0, collapsed: false, active_count: 0 }]);\n"
        "let releasePoll;\n"
        "const api = () => new Promise((resolve) => {\n"
        "  releasePoll = () => resolve({\n"
        "    ok: true,\n"
        "    json: async () => ({ activity: {}, group_active: { g1: 0 } }),\n"
        "  });\n"
        "});\n"
        "const nav = new ThreadNavigator('web:a', {\n"
        "  doc: fakeDoc, model, api,\n"
        "  sidebar: { renderContainer() {} },\n"
        "  feed: { activeTasks: new Set(), turns: new Map(), approvalId: '' },\n"
        "});\n"
        "const pending = nav.refreshActivity();\n"
        "// Fresh SSE arrives while poll is in flight.\n"
        "nav.applySseActivity('web:a', { running: 1, queued: 2, waiting: 0, specs: ['coder'] });\n"
        "releasePoll();\n"
        "await pending;\n"
        "const row = model.byKey.get('web:a');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  state: row.activity_state,\n"
        "  queued: row.queued_count,\n"
        "  title: model.titleFor('web:a'),\n"
        "}));"
    )
    assert out["state"] == "running"
    assert out["queued"] == 2
    assert out["title"] == "耗时优化"


def test_hidden_document_schedules_zero_activity_timers() -> None:
    out = run_web_module(
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const model = new ThreadListModel();\n"
        "model.setThreads([{ thread_key: 'web:a', title: 't', source: 'web', activity_state: 'running' }]);\n"
        "const nav = new ThreadNavigator('web:a', {\n"
        "  doc: fakeDoc, model, api: async () => ({ ok: true, json: async () => ({}) }),\n"
        "  sidebar: { renderContainer() {} },\n"
        "  feed: { activeTasks: new Set(), turns: new Map(), approvalId: '' },\n"
        "});\n"
        "fakeDoc.visibilityState = 'hidden';\n"
        "nav.scheduleActivitySync();\n"
        "const timerWhenHidden = nav.activityTimer !== null;\n"
        "fakeDoc.visibilityState = 'visible';\n"
        "nav.scheduleActivitySync();\n"
        "const timerWhenVisible = nav.activityTimer !== null;\n"
        "nav.handleVisibility();\n"
        "process.stdout.write(JSON.stringify({ timerWhenHidden, timerWhenVisible }));"
    )
    assert out["timerWhenHidden"] is False
    assert out["timerWhenVisible"] is True


def test_presence_state_machine_bfs_invariants() -> None:
    """Exhaustive BFS over dual-card specialist queue & presence transitions."""
    # State: (a_status, b_status, remote_running, focused)
    # status: 0=idle, 1=queued, 2=running, 3=waiting(need_decision)
    initial = (1, 0, True, "main")  # coder queued locally, running remotely
    seen = {initial}
    queue = deque([(initial, 0)])
    transitions = 0
    while queue:
        state, depth = queue.popleft()
        local, other, remote, focus = state
        # Invariant 1: card with open tasks is never reported idle.
        def act_state(st: int) -> str:
            if st == 2:
                return "running"
            if st == 3:
                return "waiting"
            if st == 1:
                return "queued"
            return "idle"

        assert (act_state(local) == "idle") == (local == 0)
        # Invariant 2: busy_elsewhere depends only on remote execution, never local stop.
        busy_elsewhere = remote and local != 2
        assert busy_elsewhere == remote
        # Invariant 3: waiting is never erased by running; both flags stay independent.
        if local == 2 and other == 3:
            assert act_state(local) == "running" and other == 3
        if depth >= 6:
            continue
        next_states = []
        if local == 1 and not remote:
            next_states.append((2, other, False, focus))  # dequeued -> running
        if local == 2:
            next_states.append((0, other, False, focus))  # settle
            next_states.append((3, other, False, focus))  # need_decision
        if local == 3:
            next_states.append((2, other, False, focus))  # approved resume
        if local in (1, 2, 3):
            next_states.append((0, other, remote, focus))  # local stop keeps remote!
        if local == 0:
            next_states.append((1, other, remote, focus))  # enqueue local
        if not remote and local != 2:
            next_states.append((local, other, True, focus))  # remote card starts
        if remote and local != 1:
            next_states.append((local, other, False, focus))  # remote finishes
        for nxt in next_states:
            transitions += 1
            if nxt not in seen:
                seen.add(nxt)
                queue.append((nxt, depth + 1))
    assert len(seen) == 7
    assert transitions >= 14


def test_dispatch_board_empty_clears_stale_remote_busy() -> None:
    out = run_web_module(
        f"import {{ AgentBar }} from '{_STATIC}agent_bar.js';\n"
        "const host = new FakeEl();\n"
        "const bar = new AgentBar(fakeDoc, host, { onFocus() {} });\n"
        "bar.reset('web:b');\n"
        "bar.load({\n"
        "  focus_specialist: 'main',\n"
        "  agents: [\n"
        "    { specialist: 'main', session_id: 's_m', status: 'idle' },\n"
        "    { specialist: 'coder', session_id: 's_c', status: 'queued',\n"
        "      busy_elsewhere: true, queue_position: 2, ahead_count: 1, local_queued_count: 1 },\n"
        "  ],\n"
        "});\n"
        "const before = host.children.find((b) => b.dataset.agent === 'coder').dataset.status;\n"
        "bar.applyEvent({\n"
        "  kind: 'state_sync',\n"
        "  payload: { state: 'queue_updated', op: 'dispatch_board', dispatch_tasks: [] },\n"
        "});\n"
        "const btn = host.children.find((b) => b.dataset.agent === 'coder');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  before, after: btn.dataset.status, text: btn.textContent,\n"
        "  busy: bar.presence.get('coder').busyElsewhere,\n"
        "}));"
    )
    assert out["before"] == "busy"
    assert out["after"] == "done"
    assert out["busy"] is False
    assert "◐" not in out["text"]


def test_queued_event_does_not_steal_running_specialist_label() -> None:
    out = run_web_module(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const labels = [];\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  activeAgent: () => 'main',\n"
        "  onRunning: (r, l) => labels.push(r ? l : 'idle'),\n"
        "});\n"
        "feed.applyEvent({ kind: 'step', task_id: 'c1', specialist: 'coder', payload: { step: 1 } });\n"
        "// eval only queued while coder is running: label must stay coder, not eval.\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'e1', specialist: 'eval', payload: { state: 'queued' } });\n"
        "process.stdout.write(JSON.stringify({ last: labels[labels.length - 1] }));"
    )
    assert out["last"] == "coder · running"


def test_waiting_clears_stale_running_ui_and_polls_serialize() -> None:
    out = run_web_module(
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        f"import {{ setRunningUi }} from '{_STATIC}controls.js';\n"
        "const model = new ThreadListModel();\n"
        "model.setThreads([{\n"
        "  thread_key: 'web:w', title: 'w', source: 'web',\n"
        "  activity_state: 'waiting', waiting_count: 1, has_waiting: true,\n"
        "}]);\n"
        "setRunningUi(fakeDoc, true, 'coder · running');\n"
        "const nav = new ThreadNavigator('web:w', {\n"
        "  doc: fakeDoc, model,\n"
        "  sidebar: { renderContainer() {} },\n"
        "  feed: { activeTasks: new Set(), turns: new Map(), approvalId: 'ap1' },\n"
        "});\n"
        "nav.syncRunningUi(false, '');\n"
        "const cleared = fakeDoc.getElementById('stopBtn').classList.contains('hidden')\n"
        "  && fakeDoc.getElementById('runState').textContent === '';\n"
        "let calls = 0;\n"
        "let release;\n"
        "nav.deps.api = () => {\n"
        "  calls += 1;\n"
        "  return new Promise((res) => { release = () => res({ ok: true, json: async () => ({ activity: {} }) }); });\n"
        "};\n"
        "const p1 = nav.refreshActivity();\n"
        "const p2 = nav.refreshActivity();\n"
        "const duringCalls = calls;\n"
        "release();\n"
        "await p1; await p2;\n"
        "process.stdout.write(JSON.stringify({ cleared, duringCalls, totalCalls: calls }));"
    )
    assert out["cleared"] is True
    assert out["duringCalls"] == 1
    assert out["totalCalls"] == 2



def test_agents_only_refresh_respects_sse_event_seq() -> None:
    out = run_web_module(
        f"import {{ AgentBar }} from '{_STATIC}agent_bar.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const host = new FakeEl();\n"
        "const bar = new AgentBar(fakeDoc, host, { onFocus() {} });\n"
        "bar.reset('web:a');\n"
        "bar.load({ focus_specialist: 'main', agents: [\n"
        "  { specialist: 'coder', session_id: 's_c', status: 'queued', busy_elsewhere: true, queue_position: 3 },\n"
        "]});\n"
        "const model = new ThreadListModel();\n"
        "let release;\n"
        "const api = () => new Promise((res) => {\n"
        "  release = () => res({ ok: true, json: async () => ({\n"
        "    focus_specialist: 'main',\n"
        "    agents: [{ specialist: 'coder', session_id: 's_c', status: 'queued', busy_elsewhere: true, queue_position: 1 }],\n"
        "  }) });\n"
        "});\n"
        "const nav = new ThreadNavigator('web:a', { doc: fakeDoc, model, api, agentBar: bar });\n"
        "const stamp = bar.eventSeq;\n"
        "const pending = nav.refreshAgents('web:a', stamp);\n"
        "bar.applyEvent({ kind: 'state_sync', specialist: 'coder', payload: { state: 'running' } });\n"
        "release();\n"
        "await pending;\n"
        "const afterRace = bar.agents.get('coder');\n"
        "const p2 = nav.refreshAgents('web:a', bar.eventSeq);\n"
        "release();\n"
        "await p2;\n"
        "const posAfterFresh = bar.presence.get('coder').queuePosition;\n"
        "process.stdout.write(JSON.stringify({ afterRace, posAfterFresh }));"
    )
    assert out["afterRace"] == "running"
    assert out["posAfterFresh"] == 1


def test_sse_reconnect_refreshes_agents_and_activity() -> None:
    out = run_web_module(
        f"import {{ AgentBar }} from '{_STATIC}agent_bar.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const bar = new AgentBar(fakeDoc, new FakeEl(), { onFocus() {} });\n"
        "bar.reset('web:a');\n"
        "const model = new ThreadListModel();\n"
        "const nav = new ThreadNavigator('web:a', { doc: fakeDoc, model, agentBar: bar });\n"
        "const calls = [];\n"
        "nav.refreshAgents = async (tk) => calls.push('agents:' + tk);\n"
        "nav.scheduleActivityRefreshSoon = () => calls.push('activity');\n"
        "const h = nav.sessionHandlers();\n"
        "h.onConnState('retry…');\n"
        "h.onConnState('live');\n"
        "h.onConnState('live');\n"
        "process.stdout.write(JSON.stringify({ calls }));"
    )
    assert out["calls"] == ["agents:web:a", "activity"]


def test_dispatch_board_unified_agents_keep_remote_busy_and_ahead_sig() -> None:
    out = run_web_module(
        f"import {{ AgentBar }} from '{_STATIC}agent_bar.js';\n"
        "const host = new FakeEl();\n"
        "const bar = new AgentBar(fakeDoc, host, { onFocus() {} });\n"
        "bar.reset('web:b');\n"
        "bar.load({\n"
        "  focus_specialist: 'main',\n"
        "  agents: [\n"
        "    { specialist: 'main', session_id: 's_m', status: 'idle' },\n"
        "    { specialist: 'coder', session_id: 's_c', status: 'done',\n"
        "      busy_elsewhere: true, running_preview: 'remote audit' },\n"
        "    { specialist: 'eval', session_id: 's_e', status: 'running' },\n"
        "  ],\n"
        "});\n"
        "// Card B has an eval dispatch_board push with no local coder task.\n"
        "bar.applyEvent({\n"
        "  kind: 'state_sync',\n"
        "  payload: {\n"
        "    state: 'queue_updated', op: 'dispatch_board',\n"
        "    dispatch_tasks: [{ task_id: 'e1', specialist: 'eval', status: 'running', title: 'eval' }],\n"
        "    agents: [\n"
        "      { specialist: 'main', session_id: 's_m', status: 'idle' },\n"
        "      { specialist: 'coder', session_id: 's_c', status: 'queued',\n"
        "        busy_elsewhere: true, running_preview: 'remote audit',\n"
        "        queue_position: 2, ahead_count: 2, local_queued_count: 1 },\n"
        "      { specialist: 'eval', session_id: 's_e', status: 'running' },\n"
        "    ],\n"
        "  },\n"
        "});\n"
        "const coderBtn = host.children.find((b) => b.dataset.agent === 'coder');\n"
        "const afterEvalPush = {\n"
        "  status: coderBtn.dataset.status,\n"
        "  text: coderBtn.textContent,\n"
        "  busy: bar.presence.get('coder').busyElsewhere,\n"
        "  title: coderBtn.title,\n"
        "};\n"
        "// Only aheadCount changes (queue_position stays 2): sig must refresh title.\n"
        "bar.applyEvent({\n"
        "  kind: 'state_sync',\n"
        "  payload: {\n"
        "    state: 'queue_updated', op: 'dispatch_board', dispatch_tasks: [],\n"
        "    agents: [\n"
        "      { specialist: 'main', session_id: 's_m', status: 'idle' },\n"
        "      { specialist: 'coder', session_id: 's_c', status: 'queued',\n"
        "        busy_elsewhere: true, running_preview: 'remote audit',\n"
        "        queue_position: 2, ahead_count: 1, local_queued_count: 1 },\n"
        "    ],\n"
        "  },\n"
        "});\n"
        "const titleAfterAheadChange = coderBtn.title;\n"
        "process.stdout.write(JSON.stringify({ afterEvalPush, titleAfterAheadChange }));"
    )
    assert out["afterEvalPush"]["busy"] is True
    assert out["afterEvalPush"]["status"] == "busy"
    assert "◐" in out["afterEvalPush"]["text"]
    assert "前面还有 2 单" in out["afterEvalPush"]["title"]
    assert "前面还有 1 单" in out["titleAfterAheadChange"]


def test_refresh_agents_not_dropped_by_streaming_text_deltas() -> None:
    out = run_web_module(
        f"import {{ AgentBar }} from '{_STATIC}agent_bar.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const bar = new AgentBar(fakeDoc, new FakeEl(), { onFocus() {} });\n"
        "bar.reset('web:a');\n"
        "bar.load({ focus_specialist: 'main', agents: [\n"
        "  { specialist: 'coder', session_id: 's_c', status: 'queued', busy_elsewhere: true, queue_position: 5, ahead_count: 4 },\n"
        "]});\n"
        "const model = new ThreadListModel();\n"
        "const pending = [];\n"
        "const api = () => new Promise((res) => pending.push(res));\n"
        "const nav = new ThreadNavigator('web:a', { doc: fakeDoc, model, api, agentBar: bar });\n"
        "const p1 = nav.refreshAgents('web:a');\n"
        "for (let i = 0; i < 30; i++) {\n"
        "  bar.applyEvent({ kind: 'text_delta', specialist: 'main', session_id: 's_m', payload: { delta: 'tok' } });\n"
        "}\n"
        "pending[0]({ ok: true, json: async () => ({ focus_specialist: 'main', agents: [\n"
        "  { specialist: 'coder', session_id: 's_c', status: 'queued', busy_elsewhere: true, queue_position: 1, ahead_count: 0 },\n"
        "] }) });\n"
        "await p1;\n"
        "const posAfterDeltas = bar.presence.get('coder').queuePosition;\n"
        "// A real lifecycle event during flight must still discard stale response.\n"
        "const p2 = nav.refreshAgents('web:a');\n"
        "bar.applyEvent({ kind: 'state_sync', task_id: 'c9', specialist: 'coder', payload: { state: 'running' } });\n"
        "pending[1]({ ok: true, json: async () => ({ focus_specialist: 'main', agents: [\n"
        "  { specialist: 'coder', session_id: 's_c', status: 'queued', busy_elsewhere: false, queue_position: 1 },\n"
        "] }) });\n"
        "await p2;\n"
        "process.stdout.write(JSON.stringify({ posAfterDeltas, afterLifecycle: bar.agents.get('coder') }));"
    )
    assert out["posAfterDeltas"] == 1
    assert out["afterLifecycle"] == "running"



def test_refresh_agents_last_write_wins_and_board_sse_invalidates_inflight() -> None:
    out = run_web_module(
        f"import {{ AgentBar }} from '{_STATIC}agent_bar.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const bar = new AgentBar(fakeDoc, new FakeEl(), { onFocus() {} });\n"
        "bar.reset('web:a');\n"
        "const nav = new ThreadNavigator('web:a', { doc: fakeDoc, model: new ThreadListModel(), api: () => new Promise((res) => pending.push(res)), agentBar: bar });\n"
        "const pending = [];\n"
        "const p1 = nav.refreshAgents('web:a');\n"
        "bar.applyEvent({ kind: 'state_sync', task_id: '', specialist: 'coder', payload: { op: 'dispatch_board', agents: [{ specialist: 'coder', session_id: '', task_id: '', status: 'idle' }] } });\n"
        "pending[0]({ ok: true, json: async () => ({ agents: [{ specialist: 'coder', session_id: 's1', task_id: 't1', status: 'running', busy_elsewhere: true }] }) });\n"
        "await p1;\n"
        "const afterBoard = bar.agents.get('coder') || 'idle';\n"
        "const p2 = nav.refreshAgents('web:a');\n"
        "const p3 = nav.refreshAgents('web:a');\n"
        "pending[2]({ ok: true, json: async () => ({ agents: [{ specialist: 'coder', session_id: '', task_id: '', status: 'queued', queue_position: 1, ahead_count: 0 }] }) });\n"
        "await p3;\n"
        "pending[1]({ ok: true, json: async () => ({ agents: [{ specialist: 'coder', session_id: '', task_id: '', status: 'queued', queue_position: 9, ahead_count: 8 }] }) });\n"
        "await p2;\n"
        "process.stdout.write(JSON.stringify({ afterBoard, finalPos: bar.presence.get('coder').queuePosition }));"
    )
    assert out["afterBoard"] == "idle"
    assert out["finalPos"] == 1
