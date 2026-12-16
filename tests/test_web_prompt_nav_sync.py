"""Regression tests: user inputs stay visible in feed and PromptNavigator.

Drives the real production ES modules (ThreadNavigator, ThreadSession,
AgentBar, FeedView, PromptNavigator, threadStore) in Node via run_web_module.
"""

from __future__ import annotations

import json

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node

_TK = "web:1797439028841"

_TURNS = [
    {
        "task_id": "task_ingress_main",
        "session_id": "sess_main_1",
        "kind": "ingress",
        "sender": "user",
        "sender_specialist": "",
        "prompt": "我想提高一下我们 compact 现在的能力",
        "prompt_truncated": False,
        "specialist": "main",
        "created_at": "2026-12-16T16:39:31+00:00",
        "updated_at": "2026-12-16T16:42:17+00:00",
        "status": "done",
        "parent_task_id": "",
        "origin_event_id": "web:web:1797439028841:abc",
        "origin_call_id": "",
        "report_status": "",
        "summary_preview": "",
        "first_seq": 100,
        "last_seq": 150,
    },
    {
        "task_id": "task_disp_tt",
        "session_id": "sess_tt_1",
        "kind": "dispatch",
        "sender": "agent",
        "sender_specialist": "main",
        "prompt": "任务：对现有 Compact 做形式化建模",
        "prompt_truncated": False,
        "specialist": "top_talent",
        "created_at": "2026-12-16T16:41:38+00:00",
        "updated_at": "2026-12-16T16:41:38+00:00",
        "status": "running",
        "parent_task_id": "task_ingress_main",
        "origin_event_id": "web:web:1797439028841:abc",
        "origin_call_id": "op_tt",
        "report_status": "",
        "summary_preview": "",
        "first_seq": 160,
        "last_seq": 190,
        "dispatch": {
            "goal": "任务：对现有 Compact 做形式化建模",
            "files": [],
            "constraints": "",
            "acceptance": "",
            "mode": "async",
            "truncated": False,
        },
    },
    {
        "task_id": "task_disp_eval",
        "session_id": "sess_eval_1",
        "kind": "dispatch",
        "sender": "agent",
        "sender_specialist": "main",
        "prompt": "任务：挖掘真实压缩会话样本",
        "prompt_truncated": False,
        "specialist": "eval",
        "created_at": "2026-12-16T16:41:38+00:00",
        "updated_at": "2026-12-16T16:41:38+00:00",
        "status": "running",
        "parent_task_id": "task_ingress_main",
        "origin_event_id": "web:web:1797439028841:abc",
        "origin_call_id": "op_eval",
        "report_status": "",
        "summary_preview": "",
        "first_seq": 161,
        "last_seq": 195,
        "dispatch": {
            "goal": "任务：挖掘真实压缩会话样本",
            "files": [],
            "constraints": "",
            "acceptance": "",
            "mode": "async",
            "truncated": False,
        },
    },
]

_AGENTS = [
    {
        "specialist": "main",
        "status": "done",
        "session_id": "sess_main_1",
        "task_id": "task_ingress_main",
    },
    {
        "specialist": "top_talent",
        "status": "running",
        "session_id": "sess_tt_1",
        "task_id": "task_disp_tt",
    },
    {
        "specialist": "eval",
        "status": "running",
        "session_id": "sess_eval_1",
        "task_id": "task_disp_eval",
    },
]

_EVENTS = [
    {
        "seq": 140,
        "thread_key": _TK,
        "task_id": "task_ingress_main",
        "session_id": "sess_main_1",
        "specialist": "main",
        "kind": "final",
        "payload": {"text": "两路分析已在后台并行跑。"},
    },
    {
        "seq": 165,
        "thread_key": _TK,
        "task_id": "task_disp_tt",
        "session_id": "sess_tt_1",
        "specialist": "top_talent",
        "kind": "state_sync",
        "payload": {"state": "running", "specialist": "top_talent"},
    },
    {
        "seq": 166,
        "thread_key": _TK,
        "task_id": "task_disp_eval",
        "session_id": "sess_eval_1",
        "specialist": "eval",
        "kind": "state_sync",
        "payload": {"state": "running", "specialist": "eval"},
    },
]

_HISTORY = {
    "thread": {
        "thread_key": _TK,
        "title": "compact",
        "updated_at": "2026-12-16T16:43:00+00:00",
    },
    "turns": _TURNS,
    "events": _EVENTS,
    "agents": _AGENTS,
    "latest_seq": 200,
    "activity_seq": 200,
    "epoch": "ep1",
    "execution_mode": "normal",
    "has_more_turns": False,
}

_HARNESS = f"""
import {{ AgentBar }} from '{_STATIC}agent_bar.js';
import {{ PromptNavigator }} from '{_STATIC}prompt_nav.js';
import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';
import {{ ThreadSession }} from '{_STATIC}session.js';
import {{ FeedView }} from '{_STATIC}turns.js';
import {{ ThreadListModel }} from '{_STATIC}sidebar.js';
import {{ threadStore }} from '{_STATIC}thread_store.js';
import {{ viewScrollKey }} from '{_STATIC}scroll_state.js';

const TK = {json.dumps(_TK)};
const HIST = {json.dumps(_HISTORY)};

function makeWorld() {{
  mockAnimationFrames();
  const timers = new Map();
  let nextTimerId = 1;
  globalThis.setTimeout = (fn, ms = 0) => {{
    const id = nextTimerId++;
    timers.set(id, {{ fn, ms }});
    return id;
  }};
  globalThis.clearTimeout = (id) => {{ timers.delete(id); }};
  threadStore.reset();
  globalThis.location = {{ hash: '#web:other' }};
  globalThis.history = {{ replaceState(_s, _t, url) {{
    if (String(url).startsWith('#')) globalThis.location.hash = String(url);
  }} }};
  const feedEl = fakeDoc.getElementById('feed');
  const navEl = fakeDoc.getElementById('promptNav');
  let nav = null;
  const promptNav = new PromptNavigator(fakeDoc, feedEl, navEl, {{ isWide: () => true }});
  const agentBar = new AgentBar(fakeDoc, fakeDoc.getElementById('agentBar'), {{
    onFocus: (spec) => {{
      feed.setViewKey(viewScrollKey(nav ? nav.curThread : '', spec));
      composer.setSpecialist(spec);
      feed.applyFilter();
      feed.syncRunning();
      if (feed.domReady) feed.restoreViewScroll();
    }},
    onSession: () => {{ feed.applyFilter(); }},
  }});
  const feed = new FeedView(fakeDoc, feedEl, {{
    onUserPrompt() {{}}, onRunning() {{}}, onApproval() {{}}, onSettled() {{}},
    activeAgent: () => agentBar.focus,
    activeSession: () => agentBar.activeSessionId(),
    currentThread: () => (nav ? nav.curThread : ''),
    onPromptIndex: () => promptNav.sync(feed),
    api: async () => ({{ ok: true, json: async () => ({{ tasks: [] }}) }}),
  }});
  const composer = {{
    specialist: 'main',
    setSpecialist(s) {{ this.specialist = s || 'main'; }},
    activateThread() {{}}, focus() {{}},
    drafts: {{ saved: new Map(), failed: new Map() }},
  }};
  const pendingHist = [];
  const sseSources = [];
  const session = new ThreadSession({{
    fetchImpl: async (url) => {{
      if (url.includes('agents_only=1')) {{
        return {{ ok: true, json: async () => ({{ agents: HIST.agents, activity_seq: HIST.activity_seq }}) }};
      }}
      return new Promise((resolve) => pendingHist.push({{
        url,
        resolve: (data) => resolve({{ ok: true, json: async () => data || HIST }}),
      }}));
    }},
    eventSourceFactory: (url) => {{
      const s = {{ url, closed: false, close() {{ this.closed = true; }} }};
      sseSources.push(s);
      return s;
    }},
  }});
  const api = async () => ({{
    ok: true,
    json: async () => ({{ agents: HIST.agents, activity_seq: HIST.activity_seq }}),
  }});
  nav = new ThreadNavigator('web:other', {{
    doc: fakeDoc,
    model: new ThreadListModel(),
    sidebar: {{ renderContainer() {{}}, findScrollable: () => null }},
    feed, session, composer,
    palette: {{ isOpen: () => false, close() {{}} }},
    groupMenu: null, agentBar, api,
    isMobile: () => false, setMobilePage() {{}},
  }});
  feed.reset();
  agentBar.reset('web:other');
  return {{ feed, promptNav, agentBar, nav, session, pendingHist, sseSources, timers }};
}}

async function settle() {{
  for (let i = 0; i < 8; i++) await Promise.resolve();
}}

async function openClean(w) {{
  const p = w.nav.open(TK);
  w.pendingHist[w.pendingHist.length - 1].resolve(HIST);
  await p;
  await settle();
}}
"""


def test_backfill_renders_user_prompt_on_provisional_live_turn() -> None:
    """An out-of-order state_sync creates the turn before /history backfills.

    The hasNewerLive branch runs applyHistory({historicalOnly, backfillOpen}).
    The user prompt must still be rendered into the turn and PromptNavigator.
    """
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p = w.nav.open(TK);
const turn = HIST.turns[0];
// Live/provisional turn arrives before /history snapshot (e.g. queued sync).
w.feed.applyEvent({
  seq: 101, thread_key: TK, task_id: turn.task_id, session_id: turn.session_id,
  specialist: 'main', kind: 'state_sync',
  payload: { state: 'queued', queue_position: 1 },
});
threadStore.applySseEvent(TK, {
  seq: 201, task_id: 'task_disp_tt', specialist: 'top_talent', kind: 'step',
  payload: { step: 2 },
}, {});
w.pendingHist[w.pendingHist.length - 1].resolve(HIST);
await p;
await settle();
const view = w.feed.turns.get(turn.task_id);
process.stdout.write(JSON.stringify({
  count: w.promptNav.count.textContent,
  items: w.promptNav.items.map((e) => e.input.text),
  userInputs: view ? view.userInputs.length : -1,
  promptRendered: view ? view.promptRendered : false,
}));
"""
    )
    assert out["userInputs"] == 1
    assert out["promptRendered"] is True
    assert out["count"] == "1"
    assert out["items"] == ["我想提高一下我们 compact 现在的能力"]


def test_backfill_hydrates_session_id_and_dispatch_card_on_provisional_turns() -> (
    None
):
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p = w.nav.open(TK);
// Optimistic ingress send before task_started assigns sessionId; user also
// steered the running top_talent task, creating a provisional turn for it.
w.feed.appendUserMessage(HIST.turns[0].prompt, 'task_ingress_main', {
  specialist: 'main', sessionId: '',
});
w.feed.appendUserMessage('补充：关注 token 用量', 'task_disp_tt', {
  isSteer: true, specialist: 'top_talent', sessionId: 'sess_tt_1',
});
threadStore.bumpLocal(TK);
w.pendingHist[w.pendingHist.length - 1].resolve(HIST);
await p;
await settle();
const ingress = w.feed.turns.get('task_ingress_main');
const disp = w.feed.turns.get('task_disp_tt');
process.stdout.write(JSON.stringify({
  ingressSid: ingress ? ingress.sessionId : '',
  hasDispatchCard: Boolean(disp && disp.dispatchCard),
}));
"""
    )
    assert out["ingressSid"] == "sess_main_1"
    assert out["hasDispatchCard"] is True


def test_inflight_local_switch_ignores_stale_web_switch_echo() -> None:
    """While a local switch is in flight, a stale echo for another specialist
    must not override it; cross-tab echoes when idle keep the existing contract."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
await openClean(w);
globalThis.fetch = () => new Promise(() => {});
const switching = w.agentBar.switchTo('top_talent');
w.agentBar.applyEvent({
  seq: 300, thread_key: TK, kind: 'state_sync', specialist: 'eval',
  payload: { state: 'switched', source: 'web', specialist: 'eval' },
});
const focusInFlight = w.agentBar.focus;
const countInFlight = w.promptNav.count.textContent;
void switching;
process.stdout.write(JSON.stringify({ focusInFlight, countInFlight }));
"""
    )
    assert out["focusInFlight"] == "top_talent"
    assert out["countInFlight"] == ""


def test_retired_epoch_history_renders_immediately_without_epoch_regression() -> (
    None
):
    """A retired-epoch /history snapshot still renders turns immediately and
    never regresses threadStore.epoch or retires the newer epoch."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('ep1');
threadStore.adoptEpoch('ep2');
threadStore.latchRun(TK, 'task_ingress_main', {
  status: 'done', seq: 150, specialist: 'main',
});
void w.nav.open(TK);
w.pendingHist[0].resolve(HIST); // pre-restart ep1 snapshot
await settle();
const ingress = w.feed.turns.get('task_ingress_main');
const firstPaint = {
  turnCount: w.feed.turns.size,
  count: w.promptNav.count.textContent,
  userInputs: ingress ? ingress.userInputs.length : -1,
  epoch: threadStore.epoch,
  ep1Retired: threadStore.retiredEpochs.has('ep1'),
  ep2Retired: threadStore.retiredEpochs.has('ep2'),
  reloadScheduled: w.timers.size > 0,
  immediateExtraRequests: w.pendingHist.length - 1,
};
for (const [id, t] of [...w.timers.entries()]) {
  w.timers.delete(id);
  t.fn();
}
await settle();
if (w.pendingHist.length > 1) {
  w.pendingHist[w.pendingHist.length - 1].resolve({ ...HIST, epoch: 'ep2' });
}
await settle();
const snap = threadStore.applyGlobalSnapshot({ epoch: 'ep2', cursor: 300, tasks: [] });
process.stdout.write(JSON.stringify({
  firstPaint,
  finalEpoch: threadStore.epoch,
  finalCount: w.promptNav.count.textContent,
  newerSnapshotDropped: Boolean(snap.dropped),
}));
"""
    )
    first = out["firstPaint"]
    assert first["turnCount"] >= 3
    assert first["userInputs"] == 1
    assert first["count"] == "1"
    assert first["epoch"] == "ep2"
    assert first["ep1Retired"] is True
    assert first["ep2Retired"] is False
    assert first["reloadScheduled"] is True
    assert first["immediateExtraRequests"] == 0
    assert out["finalEpoch"] == "ep2"
    assert out["finalCount"] == "1"
    assert out["newerSnapshotDropped"] is False


def test_persistent_retired_epoch_renders_without_regressing_store_epoch() -> (
    None
):
    """Even if the server keeps serving the retired epoch, the snapshot renders
    and threadStore.epoch must never roll back (which would drop ep2 polls)."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('ep1');
threadStore.adoptEpoch('ep2');
void w.nav.open(TK);
w.pendingHist[0].resolve(HIST);
await settle();
if (w.pendingHist.length > 1) {
  w.pendingHist[1].resolve(HIST);
}
await settle();
const snap = threadStore.applyGlobalSnapshot({ epoch: 'ep2', cursor: 400, tasks: [] });
process.stdout.write(JSON.stringify({
  turnCount: w.feed.turns.size,
  count: w.promptNav.count.textContent,
  epoch: threadStore.epoch,
  ep1Retired: threadStore.retiredEpochs.has('ep1'),
  ep2Retired: threadStore.retiredEpochs.has('ep2'),
  newerSnapshotDropped: Boolean(snap.dropped),
}));
"""
    )
    assert out["turnCount"] >= 3
    assert out["count"] == "1"
    assert out["epoch"] == "ep2"
    assert out["ep1Retired"] is True
    assert out["ep2Retired"] is False
    assert out["newerSnapshotDropped"] is False


def test_retired_epoch_revalidation_is_bounded_and_preserves_session() -> None:
    """Persistent retired-epoch responses must not loop unboundedly, must back
    off, and must not reset session.generation or session.lastSeq."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('ep1');
threadStore.adoptEpoch('ep2');
const p = w.nav.open(TK);
const genBefore = w.session.generation;
w.pendingHist[0].resolve(HIST); // retired ep1
await p;
await settle();
const afterFirst = {
  generation: w.session.generation,
  lastSeq: w.session.lastSeq,
  count: w.promptNav.count.textContent,
  epoch: threadStore.epoch,
};
const delays = [];
let resolvedRequests = 1;
for (let round = 0; round < 12; round++) {
  const id = w.session.reconnectTimer;
  const t = id !== null ? w.timers.get(id) : null;
  if (!t) break;
  w.timers.delete(id);
  delays.push(t.ms);
  t.fn();
  await settle();
  while (resolvedRequests < w.pendingHist.length) {
    w.pendingHist[resolvedRequests].resolve(HIST);
    resolvedRequests += 1;
    await settle();
  }
}
// Fire any remaining session timer once more to prove retries are exhausted.
const beforeExtra = w.pendingHist.length;
const lastId = w.session.reconnectTimer;
const lastTimer = lastId !== null ? w.timers.get(lastId) : null;
if (lastTimer) {
  w.timers.delete(lastId);
  lastTimer.fn();
}
await settle();
process.stdout.write(JSON.stringify({
  afterFirst,
  totalHistoryRequests: w.pendingHist.length,
  requestsAfterExhaustion: w.pendingHist.length - beforeExtra,
  delays,
  generationEnd: w.session.generation,
  lastSeqEnd: w.session.lastSeq,
  epochEnd: threadStore.epoch,
}));
"""
    )
    first = out["afterFirst"]
    assert first["generation"] == 1  # open() called begin() once
    assert first["generation"] == out["generationEnd"]
    assert first["lastSeq"] == 200
    assert out["lastSeqEnd"] >= 200
    assert first["count"] == "1"
    assert first["epoch"] == "ep2"
    assert out["epochEnd"] == "ep2"
    assert (
        2 <= out["totalHistoryRequests"] <= 7
    )  # initial + <=5 bounded retries
    assert out["requestsAfterExhaustion"] == 0
    assert out["delays"][0] >= 1000
    assert out["delays"] == sorted(out["delays"])


def test_background_revalidation_preserves_scroll_and_closes_old_sse() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('ep1');
threadStore.adoptEpoch('ep2');
void w.nav.open(TK);
w.pendingHist[0].resolve(HIST);
await settle();
w.feed.feedEl.scrollTop = 420;
w.feed.scroller.unpin?.();
const sseBefore = w.sseSources.filter((s) => !s.closed).length;
// Fire the scheduled revalidation timer.
for (const [id, t] of [...w.timers.entries()]) {
  w.timers.delete(id);
  t.fn();
}
await settle();
if (w.pendingHist.length > 1) {
  w.pendingHist[1].resolve({ ...HIST, epoch: 'ep2' });
}
await settle();
process.stdout.write(JSON.stringify({
  requested: w.pendingHist.length,
  scrollTop: w.feed.feedEl.scrollTop,
  sseBefore,
  sseOpenAfter: w.sseSources.filter((s) => !s.closed).length,
  count: w.promptNav.count.textContent,
  epoch: threadStore.epoch,
}));
"""
    )
    assert out["requested"] == 2
    assert out["scrollTop"] == 420
    assert out["sseOpenAfter"] == 1
    assert out["count"] == "1"
    assert out["epoch"] == "ep2"


def test_provisional_shell_turn_settles_from_history_backfill() -> None:
    """A provisional shell created before its prompt/final must receive both the
    prompt and the terminal reply when /history backfills."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const turn = HIST.turns[0];
w.feed.applyEvent({
  seq: 120, thread_key: TK, task_id: turn.task_id, session_id: turn.session_id,
  specialist: 'main', kind: 'step', payload: { step: 1, status: 'running' },
});
w.feed.markActive(turn.task_id, 'main');
w.feed.applyHistory(HIST.turns, HIST.events, {
  historicalOnly: true, backfillOpen: true, preserveScroll: true,
});
const view = w.feed.turns.get(turn.task_id);
process.stdout.write(JSON.stringify({
  terminal: view.terminal,
  text: view.composeText(),
  prompts: view.userInputs.length,
  hasActions: Boolean(view.actionsEl),
  stillActive: w.feed.activeTasks.has(turn.task_id),
  isLiveClass: view.root.classList.contains('is-live'),
}));
"""
    )
    assert out["terminal"] is True
    assert "两路分析已在后台并行跑" in out["text"]
    assert out["prompts"] == 1
    assert out["hasActions"] is True
    assert out["stillActive"] is False
    assert out["isLiveClass"] is False


def test_provisional_shell_without_specialist_visible_after_hydrate() -> None:
    """A shell created by a specialist-less sync defaults spec='main'; once
    hydrated from history while another specialist is focused, its real spec
    must make it visible and indexed."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
await openClean(w);
globalThis.fetch = async () => ({ ok: true, json: async () => ({ ok: true }) });
await w.agentBar.switchTo('top_talent');
// Provisional shell for top_talent's dispatch created without specialist.
w.feed.turns.get('task_disp_tt').root.remove();
w.feed.turns.delete('task_disp_tt');
w.feed.applyEvent({
  seq: 250, thread_key: TK, task_id: 'task_disp_tt', session_id: 'sess_tt_1',
  specialist: '', kind: 'state_sync', payload: { state: 'queued', queue_position: 1 },
});
const shell = w.feed.turns.get('task_disp_tt');
const specBefore = shell.spec;
const visibleBefore = w.feed.isTurnVisible(shell);
const p = w.nav.reloadCurrent();
threadStore.applySseEvent(TK, {
  seq: 260, task_id: 'task_disp_eval', specialist: 'eval', kind: 'step',
  payload: { step: 9 },
}, {});
w.pendingHist[w.pendingHist.length - 1].resolve(HIST);
await p;
await settle();
const view = w.feed.turns.get('task_disp_tt');
process.stdout.write(JSON.stringify({
  focus: w.agentBar.focus,
  specBefore,
  visibleBefore,
  specAfter: view.spec,
  visible: w.feed.isTurnVisible(view),
  domHidden: view.root.classList.contains('hidden'),
  hasCard: Boolean(view.dispatchCard),
  peerKeys: w.promptNav.peerItems.map((e) => e.view.key),
}));
"""
    )
    assert out["focus"] == "top_talent"
    assert out["specBefore"] == "main"
    assert out["visibleBefore"] is False
    assert out["specAfter"] == "top_talent"
    assert out["visible"] is True
    assert out["domHidden"] is False
    assert out["hasCard"] is True
    assert "task_disp_tt" in out["peerKeys"]


def test_prompt_index_syncs_even_when_restore_scroll_throws() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
let syncs = 0;
const prev = w.feed.hooks.onPromptIndex;
w.feed.hooks.onPromptIndex = () => { syncs += 1; prev(); };
w.feed.restoreViewScroll = () => { throw new Error('layout boom'); };
let threw = false;
try {
  w.feed.applyHistory(HIST.turns, HIST.events, {});
} catch {
  threw = true;
}
process.stdout.write(JSON.stringify({ threw, syncs, count: w.promptNav.count.textContent }));
"""
    )
    assert out["threw"] is True
    assert out["syncs"] >= 1
    assert out["count"] == "1"


def test_switching_threads_clears_previous_user_inputs_while_loading() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
await openClean(w);
const before = w.promptNav.count.textContent;
const p = w.nav.open('web:other');
process.stdout.write(JSON.stringify({
  before,
  afterCount: w.promptNav.count.textContent,
  afterItems: w.promptNav.items.length,
}));
"""
    )
    assert out["before"] == "1"
    assert out["afterCount"] == ""
    assert out["afterItems"] == 0


def test_prompt_nav_detects_replaced_peer_card_dom() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
await openClean(w);
const oldPeerEl = w.promptNav.peerItems[0].flashEl;
// Rebuild the dispatch turn in place (same feed.inner, same signatures) while
// the old card element is detached from the document.
const turn = HIST.turns[1];
const oldView = w.feed.turns.get(turn.task_id);
oldView.root.remove();
oldView.dispose();
w.feed.turns.delete(turn.task_id);
const fresh = w.feed.ensureTurn(turn.task_id, turn.specialist, turn.session_id);
fresh.setSourceMeta(turn);
fresh.updateDispatch({
  taskId: turn.task_id, sender: 'main', status: turn.status, dispatch: turn.dispatch,
}, w.feed.dispatchHooks());
w.feed.placeTurn(fresh, turn.first_seq);
if (oldPeerEl.isConnected !== false) oldPeerEl.isConnected = false;
w.promptNav.sync(w.feed);
const newPeerEl = w.promptNav.peerItems[0].flashEl;
process.stdout.write(JSON.stringify({
  sameRef: newPeerEl === oldPeerEl,
  boundToFresh: newPeerEl === fresh.dispatchCard.root,
}));
"""
    )
    assert out["sameRef"] is False
    assert out["boundToFresh"] is True


def test_ensure_turn_specialist_change_updates_dom_hidden_synchronously() -> (
    None
):
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
await openClean(w);
const view = w.feed.turns.get('task_ingress_main');
const hiddenBefore = view.root.classList.contains('hidden');
w.feed.ensureTurn('task_ingress_main', 'eval', 'sess_main_1');
process.stdout.write(JSON.stringify({
  hiddenBefore,
  visible: w.feed.isTurnVisible(view),
  domHidden: view.root.classList.contains('hidden'),
}));
"""
    )
    assert out["hiddenBefore"] is False
    assert out["visible"] is False
    assert out["domHidden"] is True


def test_background_revalidation_keeps_reading_mode_and_dom_ready() -> None:
    """Background /history revalidation must not reset() the feed: domReady
    stays true, READING mode stays unpinned, and a later ResizeObserver height
    change must not yank the reader to the bottom."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('ep1');
threadStore.adoptEpoch('ep2');
void w.nav.open(TK);
w.pendingHist[0].resolve(HIST);
await settle();
const feedEl = w.feed.feedEl;
feedEl.clientHeight = 400;
feedEl.scrollHeight = 2000;
feedEl.scrollTop = 180;
w.feed.scroller.unpin();
w.feed.scroller._lastClientHeight = 400;
w.feed.scroller._lastScrollHeight = 2000;
const viewBefore = w.feed.turns.get('task_ingress_main');
const inputElBefore = viewBefore.userInputs[0].el;
const domReadyBefore = w.feed.domReady;
const pinnedBefore = w.feed.scroller.pinned;
// Fire the scheduled retired-epoch revalidation timer.
for (const [id, t] of [...w.timers.entries()]) {
  w.timers.delete(id);
  t.fn();
}
await settle();
if (w.pendingHist.length > 1) {
  w.pendingHist[1].resolve({ ...HIST, epoch: 'ep2' });
}
await settle();
const domReadyAfter = w.feed.domReady;
const pinnedAfter = w.feed.scroller.pinned;
const sameInputEl = w.feed.turns.get('task_ingress_main').userInputs[0].el === inputElBefore;
// Async highlight / image load grows content height -> ResizeObserver callback.
feedEl.scrollHeight = 2600;
w.feed.scroller.onViewportResize();
process.stdout.write(JSON.stringify({
  domReadyBefore,
  pinnedBefore,
  domReadyAfter,
  pinnedAfter,
  sameInputEl,
  scrollTopAfterResize: feedEl.scrollTop,
}));
"""
    )
    assert out["domReadyBefore"] is True
    assert out["pinnedBefore"] is False
    assert out["domReadyAfter"] is True
    assert out["pinnedAfter"] is False
    assert out["sameInputEl"] is True
    assert out["scrollTopAfterResize"] == 180


def test_live_approval_turn_prompt_not_duplicated_by_backfill() -> None:
    """onDecision clears view.promptRendered so the eventual decision reply can
    render as a new user line. A historicalOnly backfill of the SAME task must
    not mistake the approval-waiting live turn for an unhydrated shell."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST,
  turns: [{ ...HIST.turns[0], status: 'running' }],
  events: [],
});
await p0;
await settle();
// Live need_decision arrives over SSE (clears promptRendered for the reply).
w.sseSources.filter((s) => !s.closed).at(-1).onmessage({
  data: JSON.stringify({
    seq: 500, thread_key: TK, kind: 'need_decision',
    task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main',
    payload: { approval_id: 'ap_1', text: '允许继续吗？' },
  }),
});
const p = w.nav.reloadCurrent();
threadStore.bumpLocal(TK);
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST,
  turns: [{ ...HIST.turns[0], status: 'need_decision' }],
  events: [
    {
      seq: 500, thread_key: TK, kind: 'need_decision',
      task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main',
      payload: { approval_id: 'ap_1', text: '允许继续吗？' },
    },
  ],
});
await p;
await settle();
const view = w.feed.turns.get('task_ingress_main');
process.stdout.write(JSON.stringify({
  promptRendered: view.promptRendered,
  hasApproval: Boolean(view.approval && view.approval.id === 'ap_1'),
  inputCount: view.userInputs.length,
  texts: view.userInputs.map((i) => i.text),
  domUserLines: view.root.querySelectorAll('.user-line').length,
  navCount: w.promptNav.count.textContent,
}));
"""
    )
    assert out["promptRendered"] is False
    assert out["hasApproval"] is True
    assert out["inputCount"] == 1
    assert out["texts"] == ["我想提高一下我们 compact 现在的能力"]
    assert out["domUserLines"] == 1
    assert out["navCount"] == "1"


def test_provisional_shell_backfilled_need_decision_shows_approval() -> None:
    """A provisional shell created by an out-of-order step before task_started
    must hydrate its prompt AND its pending approval bar from /history."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const approvals = [];
w.feed.hooks.onApproval = (a) => approvals.push(a ? a.id : null);
const p = w.nav.open(TK);
// Out-of-order step creates a provisional shell before /history returns.
w.feed.applyEvent({
  seq: 400, thread_key: TK, kind: 'step', task_id: 'task_ingress_main',
  session_id: 'sess_main_1', specialist: 'main',
  payload: { step: 1, status: 'running' },
});
threadStore.bumpLocal(TK);
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST,
  turns: [{ ...HIST.turns[0], status: 'need_decision' }],
  events: [
    {
      seq: 410, thread_key: TK, kind: 'need_decision',
      task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main',
      payload: { approval_id: 'ap_shell', text: '需要拍板：继续？' },
    },
  ],
});
await p;
await settle();
const view = w.feed.turns.get('task_ingress_main');
process.stdout.write(JSON.stringify({
  inputCount: view.userInputs.length,
  approvalId: view.approval ? view.approval.id : null,
  approvals,
  feedApprovalId: w.feed.approvalId,
}));
"""
    )
    assert out["inputCount"] == 1
    assert out["approvalId"] == "ap_shell"
    assert out["feedApprovalId"] == "ap_shell"
    assert "ap_shell" in out["approvals"]


def test_decision_resume_renders_new_input_line_on_same_turn_view() -> None:
    """Regression guard: after need_decision + historicalOnly backfill, the
    resumed decision task folded onto the same TurnView must still render its
    decision prompt as a second user line."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST,
  turns: [{ ...HIST.turns[0], status: 'running' }],
  events: [],
});
await p0;
await settle();
w.sseSources.filter((s) => !s.closed).at(-1).onmessage({
  data: JSON.stringify({
    seq: 500, thread_key: TK, kind: 'need_decision',
    task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main',
    payload: { approval_id: 'ap_1', text: '允许继续吗？' },
  }),
});
const p = w.nav.reloadCurrent();
threadStore.bumpLocal(TK);
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST,
  turns: [{ ...HIST.turns[0], status: 'need_decision' }],
  events: [],
});
await p;
await settle();
w.feed.applyEvent({
  seq: 501, thread_key: TK, kind: 'state_sync',
  task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main',
  payload: { state: 'decided', decision: 'approve' },
});
w.feed.applyEvent({
  seq: 502, thread_key: TK, kind: 'task_started',
  task_id: 'task_decision_2', session_id: 'sess_main_1', specialist: 'main',
  payload: {
    kind: 'ingress', status: 'running', parent_task_id: 'task_ingress_main',
    origin_event_id: 'decide:ap_1', prompt: '[Decision from web: approve]',
  },
});
const view = w.feed.turns.get('task_decision_2');
process.stdout.write(JSON.stringify({
  sameView: view === w.feed.turns.get('task_ingress_main'),
  texts: view.userInputs.map((i) => i.text),
}));
"""
    )
    assert out["sameView"] is True
    assert out["texts"] == [
        "我想提高一下我们 compact 现在的能力",
        "[Decision from web: approve]",
    ]


def test_sse_error_during_revalidation_keeps_history_reload() -> None:
    """If SSE drops while a retired-epoch revalidation timer is pending, the
    history revalidation must still fire and converge to the current epoch."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('ep1');
threadStore.adoptEpoch('ep2');
void w.nav.open(TK);
w.pendingHist[0].resolve(HIST); // retired ep1 -> schedules revalidation
await settle();
const timerBefore = w.session.reconnectTimer;
const es = w.sseSources.filter((s) => !s.closed).at(-1);
es.onerror();
const timerAfterError = w.session.reconnectTimer;
const timerCleared = timerAfterError === null;
const timerReplaced = timerBefore !== null && timerAfterError !== timerBefore;
// Fire whatever timer is currently scheduled.
for (const [id, t] of [...w.timers.entries()]) {
  w.timers.delete(id);
  t.fn();
}
await settle();
const historyRequestedAfterError = w.pendingHist.length;
if (w.pendingHist.length > 1) {
  w.pendingHist[1].resolve({ ...HIST, epoch: 'ep2' });
}
await settle();
process.stdout.write(JSON.stringify({
  timerBefore: timerBefore !== null,
  timerCleared,
  timerReplaced,
  historyRequestedAfterError,
  timerPendingAtEnd: w.session.reconnectTimer !== null,
  sseOpenAtEnd: w.sseSources.filter((s) => !s.closed).length,
  epoch: threadStore.epoch,
}));
"""
    )
    assert out["timerBefore"] is True
    assert out["timerReplaced"] is False
    assert out["historyRequestedAfterError"] == 2
    assert out["timerPendingAtEnd"] is False
    assert out["sseOpenAtEnd"] == 1
    assert out["epoch"] == "ep2"
