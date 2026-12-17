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
        resolveRaw: (resp) => resolve(resp),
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
  turns: [{ ...HIST.turns[0], status: 'need_decision', last_seq: 410 }],
  agents: [{ ...HIST.agents[0], status: 'need_decision' }, ...HIST.agents.slice(1)],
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
  latest_seq: 500,
  turns: [{ ...HIST.turns[0], status: 'need_decision', last_seq: 500 }],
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


def test_open_running_turns_converge_to_terminal_on_background_history() -> (
    None
):
    """Bug A: hydrated running turns that missed their terminal SSE events must
    converge (body, card status/summary, activeTasks) when a background
    /history refresh delivers the terminal snapshot."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST,
  turns: [{ ...HIST.turns[0], status: 'running' }, HIST.turns[1]],
  events: [HIST.events[1]],
});
await p0;
await settle();
const before = {
  active: w.feed.activeTasks.has('task_ingress_main'),
  cardRunning: w.feed.turns.get('task_disp_tt').dispatchCard.state.status,
};
// Background reload delivers both turns terminal WITH their events.
const p1 = w.nav.reloadCurrent();
w.pendingHist[1].resolve({
  ...HIST,
  latest_seq: 220,
  activity_seq: 220,
  turns: [
    { ...HIST.turns[0], status: 'done', last_seq: 210, completed_at: '2026-12-16T16:44:00+00:00' },
    { ...HIST.turns[1], status: 'done', report_status: 'done', summary_preview: '形式化报告已完成', last_seq: 215 },
  ],
  events: [
    { seq: 210, thread_key: TK, kind: 'final', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { text: '最终回复已送达' } },
    { seq: 215, thread_key: TK, kind: 'agent_report', task_id: 'task_disp_tt', session_id: 'sess_tt_1', specialist: 'top_talent', payload: { text: '形式化报告已完成', report_status: 'done', status: 'done' } },
  ],
});
await p1;
await settle();
const uWithEv = w.feed.turns.get('task_ingress_main');
const dWithEv = w.feed.turns.get('task_disp_tt');
const withEvents = {
  terminal: uWithEv.terminal,
  active: w.feed.activeTasks.size,
  text: uWithEv.composeText(),
  card: dWithEv.dispatchCard.state.status,
  summary: dWithEv.dispatchCard.state.summary,
};
// Second background reload has terminal turn rows WITHOUT body events.
const p2 = w.nav.open('web:other');
w.pendingHist[2].resolve({ ...HIST, turns: [], events: [], agents: [] });
await p2;
await settle();
const p3 = w.nav.open(TK);
w.pendingHist[3].resolve({
  ...HIST,
  turns: [{ ...HIST.turns[0], status: 'running' }, HIST.turns[1]],
  events: [],
});
await p3;
await settle();
const p4 = w.nav.reloadCurrent();
w.pendingHist[4].resolve({
  ...HIST,
  latest_seq: 230,
  turns: [
    { ...HIST.turns[0], status: 'done', last_seq: 225, completed_at: '2026-12-16T16:44:00+00:00' },
    { ...HIST.turns[1], status: 'done', report_status: 'done', summary_preview: '仅快照摘要', last_seq: 228 },
  ],
  events: [],
});
await p4;
await settle();
const u1 = w.feed.turns.get('task_ingress_main');
const d1 = w.feed.turns.get('task_disp_tt');
process.stdout.write(JSON.stringify({
  before,
  withEvents,
  noEventTerminal: u1.terminal,
  noEventActive: w.feed.activeTasks.size,
  noEventCard: d1.dispatchCard.state.status,
  noEventSummary: d1.dispatchCard.state.summary,
}));
"""
    )
    assert out["before"]["active"] is True
    assert out["before"]["cardRunning"] == "running"
    assert out["withEvents"]["terminal"] is True
    assert out["withEvents"]["active"] == 0
    assert "最终回复已送达" in out["withEvents"]["text"]
    assert out["withEvents"]["card"] == "done"
    assert out["withEvents"]["summary"] == "形式化报告已完成"
    assert out["noEventTerminal"] is True
    assert out["noEventActive"] == 0
    assert out["noEventCard"] == "done"
    assert out["noEventSummary"] == "仅快照摘要"


def test_open_turn_converges_with_events_and_clears_stale_approval() -> None:
    """Bug A: a live turn waiting on approval whose decision was made in
    another tab must clear its stale approval bar and render the final text."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const approvals = [];
w.feed.hooks.onApproval = (a) => approvals.push(a ? a.id : null);
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST,
  turns: [{ ...HIST.turns[0], status: 'need_decision', last_seq: 180 }],
  agents: [{ ...HIST.agents[0], status: 'need_decision' }, ...HIST.agents.slice(1)],
  events: [
    { seq: 180, thread_key: TK, kind: 'need_decision', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { approval_id: 'ap_cross', text: '继续？' } },
  ],
});
await p0;
await settle();
const p1 = w.nav.reloadCurrent();
w.pendingHist[1].resolve({
  ...HIST,
  latest_seq: 230,
  turns: [{ ...HIST.turns[0], status: 'done', last_seq: 220, completed_at: '2026-12-16T16:44:00+00:00' }],
  events: [
    { seq: 220, thread_key: TK, kind: 'final', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { text: '拍板后已完成' } },
  ],
});
await p1;
await settle();
const u = w.feed.turns.get('task_ingress_main');
process.stdout.write(JSON.stringify({
  terminal: u.terminal,
  approvalAfter: u.approval,
  feedApprovalId: w.feed.approvalId,
  lastApprovalHook: approvals.at(-1),
  active: w.feed.activeTasks.has('task_ingress_main'),
  waiting: w.feed.waitingTasks.has('task_ingress_main'),
  text: u.composeText(),
}));
"""
    )
    assert out["terminal"] is True
    assert out["approvalAfter"] is None
    assert out["feedApprovalId"] == ""
    assert out["lastApprovalHook"] is None
    assert out["active"] is False
    assert out["waiting"] is False
    assert "拍板后已完成" in out["text"]


def test_load_earlier_does_not_reactivate_turn_settled_by_live_sse() -> None:
    """Bug B: an older loadEarlier page showing D1=running must not re-add D1
    to activeTasks when live SSE already settled D1 while the fetch flew."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
await openClean(w);
w.sseSources.filter((s) => !s.closed).at(-1).onmessage({
  data: JSON.stringify({
    seq: 600, thread_key: TK, kind: 'final', task_id: 'task_disp_tt',
    session_id: 'sess_tt_1', specialist: 'top_talent',
    payload: { text: 'done already' },
  }),
});
const terminalBefore = w.feed.turns.get('task_disp_tt').terminal;
w.nav.deps.api = async () => ({
  ok: true,
  json: async () => ({
    ...HIST,
    latest_seq: 200,
    turns: [HIST.turns[1]], // stale running snapshot of D1
    events: [],
    has_more_turns: false,
  }),
});
const p = w.nav.loadEarlier('task_ingress_main');
await p;
await settle();
process.stdout.write(JSON.stringify({
  terminalBefore,
  activeAfter: w.feed.activeTasks.has('task_disp_tt'),
  activeSize: w.feed.activeTasks.size,
}));
"""
    )
    assert out["terminalBefore"] is True
    assert out["activeAfter"] is False
    assert out["activeSize"] == 1  # only task_disp_eval remains running


def test_revalidation_survives_sse_error_while_history_fetch_in_flight() -> (
    None
):
    """Bug C (race B): SSE drops while revalidation openHistory is in flight;
    scheduleReconnect grabs the timer slot before onHistory runs. When history
    returns retired ep1, the pending timer must still revalidate /history."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('ep1');
threadStore.adoptEpoch('ep2');
void w.nav.open(TK);
w.pendingHist[0].resolve(HIST); // retired ep1 -> arms revalidation timer
await settle();
// Fire revalidation timer -> openHistory in flight (reconnectTimer is now null).
const id1 = w.session.reconnectTimer;
w.timers.get(id1).fn();
w.timers.delete(id1);
await settle();
// Old SSE errors while openHistory is in flight -> scheduleReconnect takes timer.
w.sseSources.filter((s) => !s.closed).at(-1).onerror();
// Retired ep1 history arrives while reconnectTimer is held by scheduleReconnect.
w.pendingHist[1].resolve(HIST);
await settle();
// Now fire the pending timer; it must re-request /history and converge to ep2.
const id2 = w.session.reconnectTimer;
const t2 = id2 !== null ? w.timers.get(id2) : null;
if (t2) { w.timers.delete(id2); t2.fn(); }
await settle();
const requested = w.pendingHist.length;
if (requested > 2) {
  w.pendingHist[2].resolve({ ...HIST, epoch: 'ep2', latest_seq: 250 });
}
await settle();
process.stdout.write(JSON.stringify({
  requested,
  retryEnd: w.session.retryFailures,
  timerPending: w.session.reconnectTimer !== null,
}));
"""
    )
    assert out["requested"] == 3
    assert out["retryEnd"] == 0
    assert out["timerPending"] is False


def test_revalidation_survives_transient_503_on_open_session() -> None:
    """Bug C (race A): a 503 during background revalidation on an already-open
    session must keep revalidating /history instead of only reconnecting SSE."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('ep1');
threadStore.adoptEpoch('ep2');
void w.nav.open(TK);
w.pendingHist[0].resolve(HIST); // retired ep1
await settle();
// Retry 1 -> 503
const id1 = w.session.reconnectTimer;
w.timers.get(id1).fn();
w.timers.delete(id1);
await settle();
w.pendingHist[1].resolveRaw({ ok: false, status: 503 });
await settle();
// Retry 2 -> current ep2
const id2 = w.session.reconnectTimer;
const t2 = id2 !== null ? w.timers.get(id2) : null;
if (t2) { w.timers.delete(id2); t2.fn(); }
await settle();
const requested = w.pendingHist.length;
if (requested > 2) {
  w.pendingHist[2].resolve({ ...HIST, epoch: 'ep2', latest_seq: 260 });
}
await settle();
process.stdout.write(JSON.stringify({
  requested,
  retryEnd: w.session.retryFailures,
  timerPending: w.session.reconnectTimer !== null,
}));
"""
    )
    assert out["requested"] == 3
    assert out["retryEnd"] == 0
    assert out["timerPending"] is False


def test_background_refresh_prunes_forked_ghost_but_keeps_local_and_older() -> (
    None
):
    """Bug D: full-window background refresh removes turns forked away on the
    server, while keeping older loadEarlier turns and unsent optimistic turns."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
await openClean(w);
// Simulate an older prepended turn from loadEarlier.
const older = w.feed.ensureTurn('task_older', 'main', 'sess_old');
older.addUserLine('更早的问题');
w.feed.placeTurn(older, 5);
older.firstSeq = 5;
older.lastSeq = 8;
// Simulate an unsent optimistic turn (no server seq yet).
w.feed.appendUserMessage('刚发出还没落库', 'pending:optimistic', { specialist: 'main' });
// Simulate a turn whose live SSE arrived after the snapshot cursor.
w.feed.applyEvent({
  seq: 900, thread_key: TK, kind: 'task_started', task_id: 'task_live_new',
  session_id: 'sess_main_2', specialist: 'main',
  payload: { status: 'running', kind: 'ingress', prompt: '刷新期间新到的轮次' },
});
const p = w.nav.reloadCurrent();
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST,
  latest_seq: 300,
  turns: [HIST.turns[0]], // D1/D2 forked away on server
  events: HIST.events.filter((e) => e.task_id === 'task_ingress_main'),
  has_more_turns: false,
});
await p;
await settle();
const keys = [...new Set([...w.feed.turns.values()].map((v) => v.key))];
const domIds = w.feed.inner.children.map((c) => c.dataset?.taskId).filter(Boolean);
process.stdout.write(JSON.stringify({ keys, domIds }));
"""
    )
    assert "task_ingress_main" in out["keys"]
    assert "task_older" in out["keys"]
    assert "pending:optimistic" in out["keys"]
    assert "task_live_new" in out["keys"]
    assert "task_disp_tt" not in out["keys"]
    assert "task_disp_eval" not in out["keys"]
    assert "task_disp_tt" not in out["domIds"]


def test_cold_replay_step_does_not_reactivate_terminal_snapshot_turn() -> None:
    """Bug B (cold replay): when /history marks D1=done in turns[] but its
    agent_report fell outside the event window, replaying D1's old step event
    must not flip the card back to running or leak activeTasks."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST,
  turns: [
    HIST.turns[0],
    { ...HIST.turns[1], status: 'done', report_status: 'done', summary_preview: 'd1 done', started_at: '2026-12-16T16:41:38+00:00', last_seq: 190 },
    HIST.turns[2],
  ],
  events: [HIST.events[0], HIST.events[1], HIST.events[2]],
  agents: [HIST.agents[0], { ...HIST.agents[1], status: 'done' }, HIST.agents[2]],
});
await p;
await settle();
const d1 = w.feed.turns.get('task_disp_tt');
process.stdout.write(JSON.stringify({
  cardStatus: d1.dispatchCard.state.status,
  d1Active: w.feed.activeTasks.has('task_disp_tt'),
}));
"""
    )
    assert out["cardStatus"] == "done"
    assert out["d1Active"] is False


def test_steered_turn_still_hydrates_approval_from_background_history() -> None:
    """R2-1a: a turn with a prompt + steer (userInputs.length > 1) must still
    establish its approval bar when background /history delivers need_decision."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST,
  turns: [{ ...HIST.turns[0], status: 'running' }],
  events: [],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
});
await p0;
await settle();
w.feed.appendUserMessage('插话补充一句', 'task_ingress_main', { isSteer: true, specialist: 'main' });
const inputsBefore = w.feed.turns.get('task_ingress_main').userInputs.length;
const p1 = w.nav.reloadCurrent();
w.pendingHist[1].resolve({
  ...HIST,
  latest_seq: 250,
  turns: [{ ...HIST.turns[0], status: 'need_decision', last_seq: 245 }],
  agents: [{ ...HIST.agents[0], status: 'need_decision' }, ...HIST.agents.slice(1)],
  events: [
    { seq: 245, thread_key: TK, kind: 'need_decision', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { approval_id: 'ap_steer', text: '继续？' } },
  ],
});
await p1;
await settle();
const view = w.feed.turns.get('task_ingress_main');
process.stdout.write(JSON.stringify({
  inputsBefore,
  inputsAfter: view.userInputs.length,
  approvalId: view.approval?.id || null,
  feedApprovalId: w.feed.approvalId,
}));
"""
    )
    assert out["inputsBefore"] == 2
    assert out["inputsAfter"] == 2
    assert out["approvalId"] == "ap_steer"
    assert out["feedApprovalId"] == "ap_steer"


def test_replayed_same_approval_does_not_bump_approval_seq() -> None:
    """R2-1b: replaying the same approval_id during historicalOnly must not
    bump approvalSeq or replace view.approval (ThreadActions.decide compares seq)."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST,
  turns: [{ ...HIST.turns[0], status: 'running' }],
  events: [],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
});
await p0;
await settle();
w.sseSources.filter((s) => !s.closed).at(-1).onmessage({
  data: JSON.stringify({
    seq: 500, thread_key: TK, kind: 'need_decision', task_id: 'task_ingress_main',
    session_id: 'sess_main_1', specialist: 'main',
    payload: { approval_id: 'ap_same', text: '继续？' },
  }),
});
const seqBefore = w.feed.approvalSeq;
const approvalObjBefore = w.feed.turns.get('task_ingress_main').approval;
const p1 = w.nav.reloadCurrent();
w.pendingHist[1].resolve({
  ...HIST,
  latest_seq: 500,
  turns: [{ ...HIST.turns[0], status: 'need_decision', last_seq: 500 }],
  agents: [{ ...HIST.agents[0], status: 'need_decision' }, ...HIST.agents.slice(1)],
  events: [
    { seq: 500, thread_key: TK, kind: 'need_decision', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { approval_id: 'ap_same', text: '继续？' } },
  ],
});
await p1;
await settle();
process.stdout.write(JSON.stringify({
  seqBefore,
  seqAfter: w.feed.approvalSeq,
  sameApprovalObj: w.feed.turns.get('task_ingress_main').approval === approvalObjBefore,
}));
"""
    )
    assert out["seqAfter"] == out["seqBefore"]
    assert out["sameApprovalObj"] is True


def test_decided_turn_not_regressed_by_stale_need_decision_history() -> None:
    """R2-1c: after the user approves (state_sync decided at seq 503), a stale
    background /history (need_decision at seq 502) must not resurrect approval."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 140 }],
  events: [],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
});
await p0;
await settle();
const send = (ev) => w.sseSources.filter((s) => !s.closed).at(-1).onmessage({ data: JSON.stringify(ev) });
send({ seq: 502, thread_key: TK, kind: 'need_decision', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { approval_id: 'AP2', text: '继续？' } });
// Snapshot at seq 502 starts loading; user approves (503) while it is in flight.
const p1 = w.nav.reloadCurrent();
const decidedEv = { seq: 503, thread_key: TK, kind: 'state_sync', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { state: 'decided', decision: 'approve' } };
threadStore.applySseEvent(TK, decidedEv);
w.feed.applyEvent(decidedEv);
w.pendingHist[1].resolve({
  ...HIST,
  latest_seq: 502,
  turns: [{ ...HIST.turns[0], status: 'need_decision', last_seq: 502 }],
  agents: [{ ...HIST.agents[0], status: 'need_decision' }, ...HIST.agents.slice(1)],
  events: [
    { seq: 502, thread_key: TK, kind: 'need_decision', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { approval_id: 'AP2', text: '继续？' } },
  ],
});
await p1;
await settle();
const v = w.feed.turns.get('task_ingress_main');
process.stdout.write(JSON.stringify({
  approval: v.approval,
  waiting: w.feed.waitingTasks.has('task_ingress_main'),
  feedApprovalId: w.feed.approvalId,
}));
"""
    )
    assert out["approval"] is None
    assert out["waiting"] is False
    assert out["feedApprovalId"] == ""


def test_epoch_switch_refresh_keeps_newer_live_and_earlier_paginated_turns() -> (
    None
):
    """R2-2a: a normal daemon restart (new epoch, same DB with continuous seq)
    must not prune turns loaded via loadEarlier or live turns newer than the
    snapshot cursor."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
await openClean(w);
w.nav.deps.api = async () => ({
  ok: true,
  json: async () => ({
    ...HIST,
    turns: [{ ...HIST.turns[0], task_id: 'task_old_page', created_at: '2026-12-16T15:00:00+00:00', first_seq: 2, last_seq: 3 }],
    events: [],
    has_more_turns: false,
  }),
});
await w.nav.loadEarlier('task_ingress_main');
w.feed.applyEvent({
  seq: 500, thread_key: TK, kind: 'task_started', task_id: 'task_live_new',
  session_id: 'sess_main_1', specialist: 'main',
  payload: { status: 'running', kind: 'ingress', prompt: '重启前刚发出', created_at: '2026-12-16T16:45:00+00:00' },
});
const p = w.nav.reloadCurrent();
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST,
  epoch: 'ep2',
  latest_seq: 300,
  has_more_turns: true,
});
await p;
await settle();
process.stdout.write(JSON.stringify({
  keptOld: w.feed.turns.has('task_old_page'),
  keptLiveNew: w.feed.turns.has('task_live_new'),
  epoch: threadStore.epoch,
}));
"""
    )
    assert out["keptOld"] is True
    assert out["keptLiveNew"] is True
    assert out["epoch"] == "ep2"


def test_prune_uses_created_at_window_not_first_seq() -> None:
    """R2-2b: /history tails 40 turns by created_at ASC. An early-created queued
    task whose events have a recent seq is outside the created_at tail window
    and must not be pruned just because its firstSeq >= minSnapFirstSeq."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
await openClean(w);
// Early-created task whose run happened recently (high seq, old created_at).
const early = w.feed.ensureTurn('task_early_queued', 'main', 'sess_early');
early.addUserLine('很早创建后来才运行的任务');
early.setCreatedAt('2026-12-16T10:00:00+00:00');
w.feed.placeTurn(early, 180);
early.firstSeq = 180;
early.lastSeq = 190;
// Build a tail snapshot of 40 turns all created AFTER early.createdAt.
const tailTurns = Array.from({ length: 40 }, (_, i) => ({
  ...HIST.turns[0],
  task_id: 'tail_' + i,
  created_at: '2026-12-16T16:00:00+00:00',
  first_seq: 20 + i,
  last_seq: 20 + i,
}));
const p = w.nav.reloadCurrent();
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST,
  latest_seq: 200,
  turns: tailTurns,
  events: [],
  has_more_turns: true,
});
await p;
await settle();
process.stdout.write(JSON.stringify({ keptEarly: w.feed.turns.has('task_early_queued') }));
"""
    )
    assert out["keptEarly"] is True


def test_queue_deleted_turn_not_resurrected_as_failed_zombie() -> None:
    """R2-2c: a queued task deleted by the user must not be resurrected as a
    failed zombie turn by a subsequent /history containing queue_deleted."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
await openClean(w);
w.feed.applyEvent({
  seq: 300, thread_key: TK, kind: 'task_started', task_id: 'q_cancelled',
  session_id: 'sess_tt_1', specialist: 'top_talent',
  payload: { kind: 'dispatch', sender_specialist: 'main', status: 'queued', prompt: '排队任务', dispatch: { goal: '排队任务', mode: 'async' } },
});
w.feed.applyEvent({
  seq: 301, thread_key: TK, kind: 'state_sync', task_id: '', specialist: 'top_talent',
  payload: { state: 'queue_updated', op: 'deleted', task_id: 'q_cancelled' },
});
const removedLive = !w.feed.turns.has('q_cancelled');
const p = w.nav.reloadCurrent();
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST,
  latest_seq: 310,
  turns: [
    ...HIST.turns,
    { ...HIST.turns[1], task_id: 'q_cancelled', status: 'failed', queue_state: 'queue_deleted', first_seq: 300, last_seq: 305 },
  ],
  events: [
    ...HIST.events,
    { seq: 305, thread_key: TK, kind: 'error', task_id: 'q_cancelled', session_id: 'sess_tt_1', specialist: 'top_talent', payload: { error: 'cancelled' } },
  ],
});
await p;
await settle();
process.stdout.write(JSON.stringify({
  removedLive,
  hasZombie: w.feed.turns.has('q_cancelled'),
}));
"""
    )
    assert out["removedLive"] is True
    assert out["hasZombie"] is False


def test_exhausted_revalidation_recovers_on_next_sse_reconnect() -> None:
    """R2-3: after 5 bounded retries on a stuck retired epoch, a later SSE
    reconnect cycle starts a fresh bounded revalidation and converges."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('ep1');
threadStore.adoptEpoch('ep2');
void w.nav.open(TK);
let served = 0;
for (let round = 0; round < 10; round++) {
  while (served < w.pendingHist.length) {
    w.pendingHist[served].resolve(HIST); // stuck ep1
    served += 1;
    await settle();
  }
  const id = w.session.reconnectTimer;
  const t = id !== null ? w.timers.get(id) : null;
  if (!t) break;
  w.timers.delete(id);
  t.fn();
  await settle();
}
const requestsBeforeRecovery = w.pendingHist.length;
const retryBeforeRecovery = w.session.retryFailures;
// Server recovers to ep2; now SSE drops and reconnects.
w.sseSources.filter((s) => !s.closed).at(-1).onerror();
await settle();
const id2 = w.session.reconnectTimer;
const t2 = id2 !== null ? w.timers.get(id2) : null;
if (t2) { w.timers.delete(id2); t2.fn(); }
await settle();
while (served < w.pendingHist.length) {
  w.pendingHist[served].resolve({ ...HIST, epoch: 'ep2', latest_seq: 260 });
  served += 1;
  await settle();
}
process.stdout.write(JSON.stringify({
  requestsBeforeRecovery,
  retryBeforeRecovery,
  requestsAfter: w.pendingHist.length,
  histEpoch: w.feed.historyMeta?.epoch,
  retryEnd: w.session.retryFailures,
}));
"""
    )
    assert out["requestsBeforeRecovery"] == 6
    assert out["retryBeforeRecovery"] > 5
    assert out["requestsAfter"] == 7
    assert out["histEpoch"] == "ep2"
    assert out["retryEnd"] == 0


def test_load_earlier_json_resolving_after_thread_switch_is_ignored() -> None:
    """R2-4a: loadEarlier checks curThread/generation again after await r.json()
    so switching threads while json() is pending never mixes turns across threads."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
await openClean(w);
let releaseJson;
const origApi = w.nav.deps.api;
w.nav.deps.api = async (url, opts) => {
  if (!String(url).includes('before_turn=')) return origApi(url, opts);
  return {
    ok: true,
    json: async () => {
      await new Promise((r) => { releaseJson = r; });
      return {
        ...HIST,
        turns: [{ ...HIST.turns[0], task_id: 'older_from_A', prompt: 'A 的更早消息' }],
        events: [],
        has_more_turns: false,
      };
    },
  };
};
void w.nav.loadEarlier('task_ingress_main');
await settle();
const pOther = w.nav.open('web:other');
w.pendingHist[w.pendingHist.length - 1].resolve({ ...HIST, turns: [], events: [], agents: [] });
await pOther;
await settle();
releaseJson();
await settle();
process.stdout.write(JSON.stringify({
  cur: w.nav.curThread,
  contaminated: w.feed.turns.has('older_from_A'),
  turnCount: w.feed.turns.size,
}));
"""
    )
    assert out["cur"] == "web:other"
    assert out["contaminated"] is False
    assert out["turnCount"] == 0


def test_background_tail_refresh_preserves_exhausted_pagination_button() -> (
    None
):
    """R2-4b: after loadEarlier reaches the beginning (has_more_turns=false,
    button removed), a background tail-only /history refresh (has_more_turns=true)
    must not re-insert the load-earlier button above the oldest turn."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST,
  turns: [{ ...HIST.turns[1], created_at: '2026-12-16T16:41:38+00:00', first_seq: 160 }],
  events: [],
  has_more_turns: true,
});
await p0;
await settle();
const hadBtnInitially = Boolean(w.feed.loadMoreBtn);
w.nav.deps.api = async () => ({
  ok: true,
  json: async () => ({
    ...HIST,
    turns: [HIST.turns[0]],
    events: [],
    has_more_turns: false,
  }),
});
await w.nav.loadEarlier('task_disp_tt');
await settle();
const btnAfterEarlier = Boolean(w.feed.loadMoreBtn);
const p1 = w.nav.reloadCurrent();
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST,
  turns: [HIST.turns[1]],
  events: [],
  has_more_turns: true,
});
await p1;
await settle();
process.stdout.write(JSON.stringify({
  hadBtnInitially,
  btnAfterEarlier,
  btnAfterTailRefresh: Boolean(w.feed.loadMoreBtn),
  hasMoreMeta: w.feed.historyMeta?.hasMoreTurns,
  oldest: w.feed.oldestTurnId(),
}));
"""
    )
    assert out["hadBtnInitially"] is True
    assert out["btnAfterEarlier"] is False
    assert out["btnAfterTailRefresh"] is False
    assert out["hasMoreMeta"] is False
    assert out["oldest"] == "task_ingress_main"


def test_load_earlier_survives_concurrent_same_thread_background_refresh() -> (
    None
):
    """R2-4 (T5): loadEarlier started just before reloadCurrent() on the SAME
    thread must still prepend its older turns after the tail refresh resolves."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
await openClean(w);
let releaseEarlier;
const origApi = w.nav.deps.api;
w.nav.deps.api = async (url, opts) => {
  if (!String(url).includes('before_turn=')) return origApi(url, opts);
  return {
    ok: true,
    json: async () => {
      await new Promise((r) => { releaseEarlier = r; });
      return {
        ...HIST,
        turns: [{ ...HIST.turns[0], task_id: 'older_same_thread', prompt: '更早的同会话消息', first_seq: 10, last_seq: 12 }],
        events: [],
        has_more_turns: false,
      };
    },
  };
};
void w.nav.loadEarlier('task_ingress_main');
const pReload = w.nav.reloadCurrent();
await settle();
w.pendingHist[w.pendingHist.length - 1].resolve(HIST);
await settle();
await pReload;
await settle();
releaseEarlier();
await settle();
process.stdout.write(JSON.stringify({
  hasOlder: w.feed.turns.has('older_same_thread'),
  hasIngress: w.feed.turns.has('task_ingress_main'),
  navCount: w.promptNav.count.textContent,
}));
"""
    )
    assert out["hasOlder"] is True
    assert out["hasIngress"] is True
    assert out["navCount"] == "2"


def test_upstream_reconcile_respects_local_decide_and_pagination() -> None:
    """Merged upstream FeedView.reconcileHistory (wake/reconnect path) must obey
    the same watermark/local-decision and pagination-frontier invariants."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST,
  turns: [{ ...HIST.turns[1], first_seq: 160, last_seq: 165 }],
  events: [],
  has_more_turns: true,
});
await p0;
await settle();
w.nav.deps.api = async () => ({
  ok: true,
  json: async () => ({ ...HIST, turns: [HIST.turns[0]], events: [], has_more_turns: false }),
});
await w.nav.loadEarlier('task_disp_tt');
// Live need_decision (seq 502) then local decide (seq 503) on main turn.
w.feed.applyEvent({
  seq: 502, thread_key: TK, kind: 'need_decision', task_id: 'task_ingress_main',
  session_id: 'sess_main_1', specialist: 'main',
  payload: { approval_id: 'AP_REC', text: '继续？' },
});
w.feed.applyEvent({
  seq: 503, thread_key: TK, kind: 'state_sync', task_id: 'task_ingress_main',
  session_id: 'sess_main_1', specialist: 'main',
  payload: { state: 'decided', decision: 'approve' },
});
const seqBefore = w.feed.approvalSeq;
// Stale wake/reconnect snapshot still shows need_decision at seq 502.
w.feed.reconcileHistory({
  ...HIST,
  latest_seq: 502,
  turns: [{ ...HIST.turns[1], first_seq: 160, last_seq: 165 }],
  events: [],
  has_more_turns: true,
});
// Replay same approval_id via reconcile on an undecided turn.
w.feed.applyEvent({
  seq: 600, thread_key: TK, kind: 'need_decision', task_id: 'task_disp_tt',
  session_id: 'sess_tt_1', specialist: 'top_talent',
  payload: { approval_id: 'AP_TT', text: '分身请示' },
});
const seqApTt = w.feed.approvalSeq;
w.feed.reconcileHistory({
  ...HIST,
  latest_seq: 601,
  turns: [
    { ...HIST.turns[1], status: 'need_decision', first_seq: 160, last_seq: 601 },
  ],
  events: [
    { seq: 601, thread_key: TK, kind: 'need_decision', task_id: 'task_disp_tt', session_id: 'sess_tt_1', specialist: 'top_talent', payload: { approval_id: 'AP_TT', text: '分身请示' } },
  ],
  has_more_turns: true,
});
const u = w.feed.turns.get('task_ingress_main');
process.stdout.write(JSON.stringify({
  approvalResurrected: Boolean(u.approval) || w.feed.waitingTasks.has('task_ingress_main'),
  seqUnchangedAfterDecide: w.feed.approvalSeq >= seqBefore,
  seqApTtStable: w.feed.approvalSeq === seqApTt,
  loadMoreHidden: !w.feed.loadMoreBtn,
}));
"""
    )
    assert out["approvalResurrected"] is False
    assert out["seqApTtStable"] is True
    assert out["loadMoreHidden"] is True


def test_second_approval_same_task_converges_from_missed_decided_and_decision() -> (
    None
):
    """R3-1a: T1 raises approval #1 (seq 100). While offline, another tab
    approves (decided@115) and the agent raises approval #2 (need_decision@130,
    same approval_id). Background /history must replay 115 then 130 in order,
    ending on approval #2's text (not stuck on approval #1)."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 90 }],
  events: [],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
});
await p0;
await settle();
w.sseSources.filter((s) => !s.closed).at(-1).onmessage({
  data: JSON.stringify({
    seq: 250, thread_key: TK, kind: 'need_decision', task_id: 'task_ingress_main',
    session_id: 'sess_main_1', specialist: 'main',
    payload: { approval_id: 'task_ingress_main', text: '第一次审批：允许吗？' },
  }),
});
const textBefore = w.feed.turns.get('task_ingress_main').approval?.text;
const p1 = w.nav.reloadCurrent();
w.pendingHist[1].resolve({
  ...HIST,
  latest_seq: 280,
  turns: [{ ...HIST.turns[0], status: 'need_decision', last_seq: 280 }],
  agents: [{ ...HIST.agents[0], status: 'need_decision' }, ...HIST.agents.slice(1)],
  events: [
    { seq: 265, thread_key: TK, kind: 'state_sync', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { state: 'decided', decision: 'approve' } },
    { seq: 280, thread_key: TK, kind: 'need_decision', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { approval_id: 'task_ingress_main', text: '第二次审批：确认发布？' } },
  ],
});
await p1;
await settle();
const ap = w.feed.turns.get('task_ingress_main').approval;
process.stdout.write(JSON.stringify({
  textBefore,
  textAfter: ap ? ap.text : null,
  feedApprovalId: w.feed.approvalId,
}));
"""
    )
    assert out["textBefore"] == "第一次审批：允许吗？"
    assert out["textAfter"] == "第二次审批：确认发布？"
    assert out["feedApprovalId"] == "task_ingress_main"


def test_resumed_decision_turn_converges_without_false_terminal_from_parent() -> (
    None
):
    """R3-1b: T1 was decided and resumed as T2 sharing the same TurnView
    (view.key === 'T1'). A snapshot with T1=done and T2=running must NOT settle
    the shared view; a later snapshot with T1=done and T2=done MUST settle it."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST,
  turns: [{ ...HIST.turns[0], status: 'need_decision', last_seq: 180 }],
  agents: [{ ...HIST.agents[0], status: 'need_decision' }, ...HIST.agents.slice(1)],
  events: [
    { seq: 180, thread_key: TK, kind: 'need_decision', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { approval_id: 'ap_r', text: '继续？' } },
  ],
});
await p0;
await settle();
w.feed.applyEvent({
  seq: 201, thread_key: TK, kind: 'state_sync', task_id: 'task_ingress_main',
  session_id: 'sess_main_1', specialist: 'main',
  payload: { state: 'decided', decision: 'approve' },
});
w.feed.applyEvent({
  seq: 202, thread_key: TK, kind: 'task_started', task_id: 'task_resumed_2',
  session_id: 'sess_main_1', specialist: 'main',
  payload: { status: 'running', kind: 'ingress', parent_task_id: 'task_ingress_main', origin_event_id: 'decide:ap_r', prompt: '[Decision from web: approve]' },
});
const sameView = w.feed.turns.get('task_resumed_2') === w.feed.turns.get('task_ingress_main');
// Snapshot 1: parent done, resumed child still running.
const p1 = w.nav.reloadCurrent();
w.pendingHist[1].resolve({
  ...HIST,
  latest_seq: 220,
  turns: [
    { ...HIST.turns[0], status: 'done', last_seq: 205, completed_at: '2026-12-16T16:44:00+00:00' },
    { ...HIST.turns[0], task_id: 'task_resumed_2', status: 'running', parent_task_id: 'task_ingress_main', prompt: '[Decision from web: approve]', created_at: '2026-12-16T16:43:30+00:00', first_seq: 202, last_seq: 210 },
  ],
  agents: [{ ...HIST.agents[0], status: 'running', task_id: 'task_resumed_2' }, ...HIST.agents.slice(1)],
  events: [],
});
await p1;
await settle();
const v1 = w.feed.turns.get('task_resumed_2');
const stillOpenWhileChildRuns = !v1.terminal;
// Snapshot 2: both done, child final event included.
const p2 = w.nav.reloadCurrent();
w.pendingHist[2].resolve({
  ...HIST,
  latest_seq: 240,
  turns: [
    { ...HIST.turns[0], status: 'done', last_seq: 205, completed_at: '2026-12-16T16:44:00+00:00' },
    { ...HIST.turns[0], task_id: 'task_resumed_2', status: 'done', parent_task_id: 'task_ingress_main', prompt: '[Decision from web: approve]', created_at: '2026-12-16T16:43:30+00:00', first_seq: 202, last_seq: 235, completed_at: '2026-12-16T16:45:00+00:00' },
  ],
  agents: [{ ...HIST.agents[0], status: 'done', task_id: 'task_resumed_2' }, ...HIST.agents.slice(1)],
  events: [
    { seq: 235, thread_key: TK, kind: 'final', task_id: 'task_resumed_2', session_id: 'sess_main_1', specialist: 'main', payload: { text: '恢复任务已完成' } },
  ],
});
await p2;
await settle();
const v2 = w.feed.turns.get('task_resumed_2');
process.stdout.write(JSON.stringify({
  sameView,
  stillOpenWhileChildRuns,
  settledAfterChildDone: v2.terminal,
  text: v2.composeText(),
  inputs: v2.userInputs.map((i) => i.text),
}));
"""
    )
    assert out["sameView"] is True
    assert out["stillOpenWhileChildRuns"] is True
    assert out["settledAfterChildDone"] is True
    assert "恢复任务已完成" in out["text"]
    assert out["inputs"] == [
        "我想提高一下我们 compact 现在的能力",
        "[Decision from web: approve]",
    ]


def test_decision_prompt_hydrates_without_task_started_and_never_duplicates() -> (
    None
):
    """R3-1c: after loadEarlier scrambles Map insertion order, a compact
    /history with [Decision from ...] but no task_started must attach to the
    LATEST session turn, render once, and never duplicate on later refreshes."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
await openClean(w);
w.nav.deps.api = async () => ({
  ok: true,
  json: async () => ({
    ...HIST,
    turns: [{ ...HIST.turns[0], task_id: 'ancient_turn', prompt: '远古问题', created_at: '2026-12-16T10:00:00+00:00', first_seq: 2, last_seq: 5 }],
    events: [],
    has_more_turns: false,
  }),
});
await w.nav.loadEarlier('task_ingress_main');
const decisionTurn = {
  ...HIST.turns[0],
  task_id: 'task_dec_compact',
  status: 'done',
  parent_task_id: 'task_ingress_main',
  prompt: '[Decision from web: 确认继续]',
  created_at: '2026-12-16T16:43:00+00:00',
  updated_at: '2026-12-16T16:44:00+00:00',
  completed_at: '2026-12-16T16:44:00+00:00',
  first_seq: 300,
  last_seq: 310,
};
const snap = {
  ...HIST,
  latest_seq: 320,
  turns: [HIST.turns[0], decisionTurn],
  events: [
    HIST.events[0],
    { seq: 310, thread_key: TK, kind: 'final', task_id: 'task_dec_compact', session_id: 'sess_main_1', specialist: 'main', payload: { text: '决策后续已完成' } },
  ],
  has_more_turns: false,
};
const p1 = w.nav.reloadCurrent();
w.pendingHist[1].resolve(snap);
await p1;
await settle();
const p2 = w.nav.reloadCurrent();
w.pendingHist[2].resolve(snap);
await p2;
await settle();
const target = w.feed.turns.get('task_dec_compact');
process.stdout.write(JSON.stringify({
  attachedToLatest: target === w.feed.turns.get('task_ingress_main'),
  notAttachedToAncient: target !== w.feed.turns.get('ancient_turn'),
  texts: target.userInputs.map((i) => i.text),
}));
"""
    )
    assert out["attachedToLatest"] is True
    assert out["notAttachedToAncient"] is True
    assert out["texts"] == [
        "我想提高一下我们 compact 现在的能力",
        "[Decision from web: 确认继续]",
    ]


def test_new_epoch_with_rewound_cursor_resets_lastseq_and_full_reloads() -> (
    None
):
    """R3-2: switching to a fresh DB (E2, latest_seq=80) while session.lastSeq=500
    must reset session.lastSeq to 80 and do a clean full reload (no stale E1 DOM)."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('E1');
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({ ...HIST, epoch: 'E1', latest_seq: 400 });
await p0;
await settle();
w.sseSources.filter((s) => !s.closed).at(-1).onmessage({
  data: JSON.stringify({ seq: 500, thread_key: TK, kind: 'state_sync', payload: { state: 'notice', text: 'tick' } }),
});
const seqBefore = w.session.lastSeq;
threadStore.adoptEpoch('E2');
const p1 = w.nav.reloadCurrent();
w.pendingHist[1].resolve({
  ...HIST,
  epoch: 'E2',
  latest_seq: 80,
  turns: [{ ...HIST.turns[0], task_id: 'fresh_db_turn', prompt: '新库的第一条消息', first_seq: 70, last_seq: 80 }],
  events: [],
});
await p1;
await settle();
const sseUrl = w.sseSources.at(-1).url;
process.stdout.write(JSON.stringify({
  seqBefore,
  seqAfter: w.session.lastSeq,
  sseUrl,
  hasOldTurn: w.feed.turns.has('task_disp_tt'),
  hasFreshTurn: w.feed.turns.has('fresh_db_turn'),
}));
"""
    )
    assert out["seqBefore"] == 500
    assert out["seqAfter"] == 80
    assert "after_seq=80" in out["sseUrl"]
    assert out["hasOldTurn"] is False
    assert out["hasFreshTurn"] is True


def test_activity_poll_restarts_exhausted_revalidation_while_sse_stays_live() -> (
    None
):
    """R3-3: rolling restart >35s with SSE staying live on E2 while /history
    keeps hitting the old E1 worker. Periodic refreshActivity() must restart a
    bounded revalidation budget so the view converges once /history catches up."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('ep1');
threadStore.adoptEpoch('ep2');
void w.nav.open(TK);
let served = 0;
const serve = async (ep) => {
  while (served < w.pendingHist.length) {
    w.pendingHist[served].resolve({ ...HIST, epoch: ep, latest_seq: 250 });
    served += 1;
    await settle();
  }
};
await serve('ep1');
for (let i = 0; i < 10 && w.session.reconnectTimer !== null; i++) {
  const id = w.session.reconnectTimer;
  const t = w.timers.get(id);
  w.timers.delete(id);
  t.fn();
  await settle();
  await serve('ep1');
}
const exhaustedRetry = w.session.retryFailures;
const requestsBeforePoll = w.pendingHist.length;
// SSE never errors; periodic activity poll runs and sees history still stale.
w.nav.deps.api = async () => ({
  ok: true,
  json: async () => ({ epoch: 'ep2', threads: [], groups: [] }),
});
await w.nav.refreshActivity();
await settle();
const pollArmedTimer = w.session.reconnectTimer !== null;
if (w.session.reconnectTimer !== null) {
  const id = w.session.reconnectTimer;
  const t = w.timers.get(id);
  w.timers.delete(id);
  t.fn();
  await settle();
}
await serve('ep2');
process.stdout.write(JSON.stringify({
  exhaustedRetry,
  requestsBeforePoll,
  pollArmedTimer,
  histEpoch: w.feed.historyMeta?.epoch,
  retryEnd: w.session.retryFailures,
}));
"""
    )
    assert out["exhaustedRetry"] > 5
    assert out["requestsBeforePoll"] == 6
    assert out["pollArmedTimer"] is True
    assert out["histEpoch"] == "ep2"
    assert out["retryEnd"] == 0


def test_empty_snapshot_never_prunes_live_turn_that_arrived_in_flight() -> None:
    """R3-4a: an empty /history (latest_seq=0, turns=[]) in flight while SSE
    delivers a new task_started(seq=50) must not prune that new live turn."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({ ...HIST, latest_seq: 0, turns: [], events: [], agents: [] });
await p0;
await settle();
const p1 = w.nav.reloadCurrent();
w.feed.applyEvent({
  seq: 50, thread_key: TK, kind: 'task_started', task_id: 'live_arrived',
  session_id: 'sess_main_1', specialist: 'main',
  payload: { status: 'running', kind: 'ingress', prompt: '刚发的新消息', created_at: '2026-12-16T16:50:00+00:00' },
});
w.pendingHist[1].resolve({ ...HIST, latest_seq: 0, turns: [], events: [], agents: [] });
await p1;
await settle();
process.stdout.write(JSON.stringify({ kept: w.feed.turns.has('live_arrived') }));
"""
    )
    assert out["kept"] is True


def test_same_epoch_server_rewind_triggers_clean_full_reload_removing_ghosts() -> (
    None
):
    """R3-4b: after paginating up to seq 800, the server rolls back to seq 600
    (deleting T61..T80). Because latest_seq(600) < baseSeq(800), onHistory must
    do a clean full reload rather than keeping seq>snapLatest ghosts."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({ ...HIST, latest_seq: 780 });
await p0;
await settle();
w.sseSources.filter((s) => !s.closed).at(-1).onmessage({
  data: JSON.stringify({
    seq: 800, thread_key: TK, kind: 'task_started', task_id: 'ghost_rolled_back',
    session_id: 'sess_main_1', specialist: 'main',
    payload: { status: 'running', kind: 'ingress', prompt: '即将被回滚的轮次', created_at: '2026-12-16T16:48:00+00:00' },
  }),
});
const hadGhost = w.feed.turns.has('ghost_rolled_back');
const p1 = w.nav.reloadCurrent();
w.pendingHist[1].resolve({
  ...HIST,
  latest_seq: 600,
  turns: [HIST.turns[0]],
  events: [],
});
await p1;
await settle();
process.stdout.write(JSON.stringify({
  hadGhost,
  ghostAfter: w.feed.turns.has('ghost_rolled_back'),
  keptIngress: w.feed.turns.has('task_ingress_main'),
  seqAfter: w.session.lastSeq,
}));
"""
    )
    assert out["hadGhost"] is True
    assert out["ghostAfter"] is False
    assert out["keptIngress"] is True
    assert out["seqAfter"] == 600


def test_global_cursor_or_sse_ahead_of_snapshot_does_not_trigger_rewind_reset() -> (
    None
):
    """R4-1a: threadStore.threadSeq polluted by global activity cursor (e.g. 5000
    from another thread), or live SSE slightly ahead of /history (120 vs 115),
    must NEVER trigger feed.reset() / full reload during streaming."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('E1');
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST,
  epoch: 'E1',
  latest_seq: 230,
  activity_seq: 230,
  turns: [{ ...HIST.turns[0], status: 'running', first_seq: 220, last_seq: 230 }],
  events: [],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
});
await p0;
await settle();
// Pollute global store cursor (e.g. activity snapshot from busier threads).
threadStore.applyGlobalSnapshot({ epoch: 'E1', cursor: 5000, tasks: [] });
// Live SSE streams up to 250 while a /history snapshot at 240 is in flight.
const es = w.sseSources.filter((s) => !s.closed).at(-1);
es.onmessage({ data: JSON.stringify({ seq: 250, thread_key: TK, kind: 'text_delta', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { step: 1, delta: '正在流式输出' } }) });
const viewBefore = w.feed.turns.get('task_ingress_main');
const p1 = w.nav.reloadCurrent();
w.pendingHist[1].resolve({
  ...HIST,
  epoch: 'E1',
  latest_seq: 240,
  activity_seq: 240,
  turns: [{ ...HIST.turns[0], status: 'running', first_seq: 220, last_seq: 240 }],
  events: [],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
});
await p1;
await settle();
process.stdout.write(JSON.stringify({
  sameViewObject: w.feed.turns.get('task_ingress_main') === viewBefore,
  domReady: w.feed.domReady,
  textKept: w.feed.turns.get('task_ingress_main').composeText().includes('正在流式输出'),
}));
"""
    )
    assert out["sameViewObject"] is True
    assert out["domReady"] is True
    assert out["textKept"] is True


def test_same_epoch_rewind_detected_from_previous_history_cursor() -> None:
    """R4-1b: even when threadStore.threadSeq is 0 (no live SSE yet), a same-epoch
    /history cursor regressing below the previous /history snapshot cursor
    (800 -> 600 after rollback) must trigger a clean full reload."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('E1');
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST,
  epoch: 'E1',
  latest_seq: 800,
  turns: [
    HIST.turns[0],
    { ...HIST.turns[0], task_id: 'ghost_t80', prompt: 'T80 幽灵', created_at: '2026-12-16T16:49:00+00:00', first_seq: 790, last_seq: 800 },
  ],
  events: [],
});
await p0;
await settle();
// Force threadSeq to 0 to simulate cold store without SSE watermark.
threadStore.entries.get(TK).lastSseSeq = 0;
const p1 = w.nav.reloadCurrent();
w.pendingHist[1].resolve({
  ...HIST,
  epoch: 'E1',
  latest_seq: 600,
  turns: [HIST.turns[0]],
  events: [],
});
await p1;
await settle();
process.stdout.write(JSON.stringify({
  ghostRemoved: !w.feed.turns.has('ghost_t80'),
  keptIngress: w.feed.turns.has('task_ingress_main'),
}));
"""
    )
    assert out["ghostRemoved"] is True
    assert out["keptIngress"] is True


def test_missed_delta_step_and_steer_backfill_without_duplicate_replay() -> None:
    """R4-2a/2b: missed text_delta / step / steered while offline are backfilled
    by background /history, and a SECOND background /history must not duplicate
    err-box, sys-line, steer lines, or interrupted text on any view."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST,
  latest_seq: 210,
  turns: [
    { ...HIST.turns[0], status: 'running', last_seq: 205 },
    { ...HIST.turns[1], status: 'failed', last_seq: 208 },
  ],
  agents: [{ ...HIST.agents[0], status: 'running' }, { ...HIST.agents[1], status: 'failed' }, HIST.agents[2]],
  events: [
    { seq: 208, thread_key: TK, kind: 'error', task_id: 'task_disp_tt', session_id: 'sess_tt_1', specialist: 'top_talent', payload: { error: '工具执行失败' } },
  ],
});
await p0;
await settle();
const snap = {
  ...HIST,
  latest_seq: 240,
  turns: [
    { ...HIST.turns[0], status: 'running', last_seq: 230 },
    { ...HIST.turns[1], status: 'failed', last_seq: 208 },
  ],
  agents: [{ ...HIST.agents[0], status: 'running' }, { ...HIST.agents[1], status: 'failed' }, HIST.agents[2]],
  events: [
    { seq: 208, thread_key: TK, kind: 'error', task_id: 'task_disp_tt', session_id: 'sess_tt_1', specialist: 'top_talent', payload: { error: '工具执行失败' } },
    { seq: 220, thread_key: TK, kind: 'step', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { step: 2, status: 'running', channel: 'tool_call', name: 'bash' } },
    { seq: 225, thread_key: TK, kind: 'text_delta', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { step: 3, delta: '断线期间的增量文本' } },
    { seq: 230, thread_key: TK, kind: 'state_sync', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { state: 'steered', text: '断线期间的插话' } },
  ],
};
const p1 = w.nav.reloadCurrent();
w.pendingHist[1].resolve(snap);
await p1;
await settle();
const p2 = w.nav.reloadCurrent();
w.pendingHist[2].resolve(snap);
await p2;
await settle();
const u = w.feed.turns.get('task_ingress_main');
const d = w.feed.turns.get('task_disp_tt');
process.stdout.write(JSON.stringify({
  hasDelta: u.composeText().includes('断线期间的增量文本'),
  steerCount: u.userInputs.filter((i) => i.isSteer && i.text === '断线期间的插话').length,
  errBoxCount: d.root.querySelectorAll('.err-box').length,
  hasStep: u.steps.byNum.has(2),
}));
"""
    )
    assert out["hasDelta"] is True
    assert out["steerCount"] == 1
    assert out["errBoxCount"] == 1
    assert out["hasStep"] is True


def test_cross_step_compacted_delta_strips_rendered_prefix_on_replay() -> None:
    """R4-2c: /history compacts cross-step deltas into {step:2, delta:'Hello\\n\\nWorld'}
    while the view already rendered step 1 ('Hello'). Replay must strip the
    rendered prefix instead of duplicating 'Hello'."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST,
  latest_seq: 210,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 205 }],
  events: [],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
});
await p0;
await settle();
w.feed.applyEvent({
  seq: 212, thread_key: TK, kind: 'text_delta', task_id: 'task_ingress_main',
  session_id: 'sess_main_1', specialist: 'main',
  payload: { step: 1, delta: 'Hello' },
});
const p1 = w.nav.reloadCurrent();
w.pendingHist[1].resolve({
  ...HIST,
  latest_seq: 220,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 214 }],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
  events: [
    { seq: 214, thread_key: TK, kind: 'text_delta', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { step: 2, delta: 'Hello\\n\\nWorld' } },
  ],
});
await p1;
await settle();
process.stdout.write(JSON.stringify({
  text: w.feed.turns.get('task_ingress_main').composeText(),
}));
"""
    )
    assert out["text"].replace("\r\n", "\n") == "Hello\n\nWorld"


def test_reconcile_steer_echo_claims_optimistic_steer_without_duplicate() -> None:
    """R4-2d: a locally rendered optimistic steer line must be claimed (not
    duplicated) when reconcileHistory replays its state_sync:'steered' echo."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const runningTurn = { ...HIST.turns[0], status: 'running', last_seq: 150 };
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({ ...HIST, turns: [runningTurn], events: [], agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)] });
await p0;
await settle();
w.feed.appendUserMessage('乐观插话内容', 'task_ingress_main', { isSteer: true, specialist: 'main' });
w.feed.reconcileHistory({
  ...HIST,
  latest_seq: 260,
  turns: [runningTurn],
  events: [
    { seq: 255, thread_key: TK, kind: 'state_sync', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { state: 'steered', text: '乐观插话内容' } },
  ],
});
const p1 = w.nav.reloadCurrent();
w.pendingHist[1].resolve({
  ...HIST,
  latest_seq: 260,
  turns: [runningTurn],
  events: [
    { seq: 255, thread_key: TK, kind: 'state_sync', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { state: 'steered', text: '乐观插话内容' } },
  ],
});
await p1;
await settle();
const u = w.feed.turns.get('task_ingress_main');
process.stdout.write(JSON.stringify({
  steerLines: u.userInputs.filter((i) => i.isSteer && i.text === '乐观插话内容').length,
}));
"""
    )
    assert out["steerLines"] == 1


def test_stale_running_snapshot_does_not_override_live_need_decision_phase() -> (
    None
):
    """R4-3: snapshot row says T1=running(last_seq=110), but live SSE already
    delivered need_decision(seq=115) before loadTurns runs. T1 must not be put
    back into activeTasks."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST,
  latest_seq: 105,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 105 }],
  events: [],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
});
await p0;
await settle();
const p1 = w.nav.reloadCurrent();
const nd = { seq: 315, thread_key: TK, kind: 'need_decision', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { approval_id: 'ap_lag', text: '等待拍板' } };
threadStore.applySseEvent(TK, nd);
w.feed.applyEvent(nd);
w.pendingHist[1].resolve({
  ...HIST,
  latest_seq: 310,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 310 }],
  events: [],
  agents: [{ ...HIST.agents[0], status: 'need_decision' }, ...HIST.agents.slice(1)],
});
await p1;
await settle();
process.stdout.write(JSON.stringify({
  active: w.feed.activeTasks.has('task_ingress_main'),
  waiting: w.feed.waitingTasks.has('task_ingress_main'),
  approval: w.feed.turns.get('task_ingress_main').approval?.id || null,
}));
"""
    )
    assert out["active"] is False
    assert out["waiting"] is True
    assert out["approval"] == "ap_lag"


def test_live_sse_delta_after_load_earlier_does_not_duplicate_rendered_text() -> None:
    """loadEarlier paginates older turns (advancing view.lastSeq to 505) while
    the live SSE stream is still at after_seq=45. When SSE then catches up and
    delivers seq=503 (already rendered by loadEarlier), it must not duplicate."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST,
  latest_seq: 45,
  has_more_turns: true,
  turns: [HIST.turns[1]],
  events: [],
});
await p0;
await settle();
const es = w.sseSources.filter((s) => !s.closed).at(-1);
const origApi = w.nav.deps.api;
w.nav.deps.api = async (url, opts) => {
  if (!String(url).includes('before_turn=')) return origApi(url, opts);
  return {
    ok: true,
    json: async () => ({
      ...HIST,
      latest_seq: 45,
      has_more_turns: false,
      turns: [{ ...HIST.turns[0], status: 'running', last_seq: 505 }],
      agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
      events: [
        { seq: 503, thread_key: TK, kind: 'text_delta', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { step: 1, delta: 'thinking' } },
        { seq: 505, thread_key: TK, kind: 'step', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { step: 1, status: 'running' } },
      ],
    }),
  };
};
await w.nav.loadEarlier(HIST.turns[1].task_id);
await settle();
es.onmessage({
  data: JSON.stringify({
    seq: 503, thread_key: TK, kind: 'text_delta', task_id: 'task_ingress_main',
    session_id: 'sess_main_1', specialist: 'main',
    payload: { step: 1, delta: 'thinking' },
  }),
});
await settle();
const u = w.feed.turns.get('task_ingress_main');
process.stdout.write(JSON.stringify({
  text: u.composeText(),
  lastSeq: u.lastSeq,
}));
"""
    )
    assert out["text"] == "thinking"


def test_optimistic_steer_does_not_resurrect_approval_on_stale_backfill() -> None:
    """User steers while an approval is pending (clears approval, marks turn
    active, sets lastSeq=Infinity). A background /history snapshot taken before
    the steer reached the server still carries need_decision@534; replay must
    not resurrect the approval bar."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST,
  latest_seq: 210,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 205 }],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
  events: [],
});
await p0;
await settle();
const es = w.sseSources.filter((s) => !s.closed).at(-1);
es.onmessage({
  data: JSON.stringify({
    seq: 534, thread_key: TK, kind: 'need_decision', task_id: 'task_ingress_main',
    session_id: 'sess_main_1', specialist: 'main',
    payload: { approval_id: 'AP1', text: 'continue?' },
  }),
});
await settle();
const apView = () => [...new Set(w.feed.turns.values())].find((v) => v.approval);
const ownerView = apView();
const hadApproval = Boolean(ownerView);
w.feed.appendUserMessage('steer note', 'task_ingress_main', {
  isSteer: true, specialist: 'main',
});
const clearedBySteer = !apView();
const p1 = w.nav.reloadCurrent();
w.pendingHist[1].resolve({
  ...HIST,
  latest_seq: 534,
  turns: [{ ...HIST.turns[0], status: 'need_decision', last_seq: 534 }],
  events: [
    { seq: 534, thread_key: TK, kind: 'need_decision', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { approval_id: 'AP1', text: 'continue?' } },
  ],
});
await p1;
await settle();
process.stdout.write(JSON.stringify({
  hadApproval,
  clearedBySteer,
  resurrected: Boolean(apView()),
}));
"""
    )
    assert out["hadApproval"] is True
    assert out["clearedBySteer"] is True
    assert out["resurrected"] is False


def test_retired_epoch_memory_cache_is_evicted_and_revalidates_bounded() -> None:
    """PR #110 browser cache + retired epoch: a cached snapshot from a retired
    epoch must not loop through applyCached/304 forever or reset retryFailures.
    It is evicted on sight, retries stay bounded, and a fresh epoch converges."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('ep1');
threadStore.adoptEpoch('ep2');
w.session.cache.put(TK, { ...HIST, epoch: 'ep1' }, '"etag-ep1"');
void w.nav.open(TK);
await settle();
const memAfterFirst = w.session.cache.getMemory(TK)?.entry?.data?.epoch || null;
// Simulate server still returning retired ep1 (200) on background revalidate.
if (w.pendingHist.length > 0) {
  w.pendingHist[w.pendingHist.length - 1].resolve({ ...HIST, epoch: 'ep1' });
}
await settle();
const memAfterRevalidate = w.session.cache.getMemory(TK)?.entry?.data?.epoch || null;
for (let i = 0; i < 12; i++) {
  const id = w.session.reconnectTimer;
  if (id === null) break;
  const t = w.timers.get(id);
  if (!t) break;
  w.timers.delete(id);
  t.fn();
  await settle();
  if (w.pendingHist.length > 1 + i) {
    w.pendingHist[w.pendingHist.length - 1].resolve({ ...HIST, epoch: 'ep1' });
  }
  await settle();
}
const requestsBeforeFresh = w.pendingHist.length;
// Bounded retries exhausted while server kept serving retired ep1; the next
// SSE error/reconnect re-arms revalidation and converges once ep2 is served.
w.sseSources.filter((s) => !s.closed).at(-1)?.onerror?.();
await settle();
const id2 = w.session.reconnectTimer;
if (id2 !== null && w.timers.has(id2)) {
  const t2 = w.timers.get(id2);
  w.timers.delete(id2);
  t2.fn();
  await settle();
}
if (w.pendingHist.length > requestsBeforeFresh) {
  w.pendingHist[w.pendingHist.length - 1].resolve({ ...HIST, epoch: 'ep2', latest_seq: 250 });
  await settle();
}
process.stdout.write(JSON.stringify({
  memAfterFirst,
  memAfterRevalidate,
  requestsBeforeFresh,
  retryEnd: w.session.retryFailures,
  feedEpoch: w.feed.historyMeta?.epoch || '',
  hasPrompt: w.feed.turns.get('task_ingress_main')?.userInputs?.length === 1,
}));
"""
    )
    assert out["memAfterFirst"] is None
    assert out["memAfterRevalidate"] is None
    assert 1 <= out["requestsBeforeFresh"] <= 9
    assert out["feedEpoch"] == "ep2"
    assert out["hasPrompt"] is True


def test_same_step_compacted_delta_strips_rendered_prefix_on_replay() -> None:
    """R5-1a: SSE rendered 'Hello ' (step 1, seq 212); reconnect missed 'world'.
    /history compacts step 1 into {seq:214, step:1, delta:'Hello world'}; replay
    must strip the already-rendered prefix even though step === _lastStep."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 210,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 205 }],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
  events: [],
});
await p0;
await settle();
w.feed.applyEvent({
  seq: 212, thread_key: TK, kind: 'text_delta', task_id: 'task_ingress_main',
  session_id: 'sess_main_1', specialist: 'main',
  payload: { step: 1, delta: 'Hello ' },
});
const p1 = w.nav.reloadCurrent();
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST, latest_seq: 220,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 214 }],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
  events: [
    { seq: 214, thread_key: TK, kind: 'text_delta', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { step: 1, delta: 'Hello world' } },
  ],
});
await p1;
await settle();
const u = w.feed.turns.get('task_ingress_main');
process.stdout.write(JSON.stringify({ text: u.composeText() }));
"""
    )
    assert out["text"] == "Hello world"


def test_sealed_segment_compacted_delta_appends_unseen_suffix() -> None:
    """R5-1b: step 1 text 'Hello' was sealed into _segments by an approval
    (_rawText cleared). A compacted snapshot delta 'Hello done' must align
    against the full rendered text (_segments + _rawText) and ingest only the
    unseen suffix instead of dropping it or duplicating 'Hello'."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 210,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 205 }],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
  events: [],
});
await p0;
await settle();
w.feed.applyEvent({
  seq: 212, thread_key: TK, kind: 'text_delta', task_id: 'task_ingress_main',
  session_id: 'sess_main_1', specialist: 'main',
  payload: { step: 1, delta: 'Hello' },
});
w.feed.applyEvent({
  seq: 213, thread_key: TK, kind: 'need_decision', task_id: 'task_ingress_main',
  session_id: 'sess_main_1', specialist: 'main',
  payload: { approval_id: 'AP1', text: 'Hello' },
});
await settle();
const u = w.feed.turns.get('task_ingress_main');
const sealedBefore = [...u._segments];
const p1 = w.nav.reloadCurrent();
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST, latest_seq: 220,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 214 }],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
  events: [
    { seq: 214, thread_key: TK, kind: 'text_delta', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { step: 1, delta: 'Hello done' } },
  ],
});
await p1;
await settle();
process.stdout.write(JSON.stringify({
  sealedBefore,
  text: u.composeText(),
}));
"""
    )
    assert out["sealedBefore"] == ["Hello"]
    assert " done" in out["text"]
    assert out["text"].count("Hello") == 1


def test_terminal_turn_renders_late_steer_echo_on_replay() -> None:
    """R5-2a: T1 finished at seq 215 (terminal=true), then the server emitted a
    late steered echo at seq 220. Snapshot replay must still render the steer
    line even though the view is already terminal."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({ ...HIST, latest_seq: 210, events: [] });
await p0;
await settle();
w.feed.applyEvent({
  seq: 215, thread_key: TK, kind: 'final', task_id: 'task_ingress_main',
  session_id: 'sess_main_1', specialist: 'main',
  payload: { text: 'done first' },
});
const p1 = w.nav.reloadCurrent();
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST, latest_seq: 220,
  turns: [{ ...HIST.turns[0], status: 'done', last_seq: 220 }],
  events: [
    { seq: 215, thread_key: TK, kind: 'final', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { text: 'done first' } },
    { seq: 220, thread_key: TK, kind: 'state_sync', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { state: 'steered', text: 'late steer note' } },
  ],
});
await p1;
await settle();
const u = w.feed.turns.get('task_ingress_main');
process.stdout.write(JSON.stringify({
  steerCount: u.userInputs.filter((i) => i.isSteer && i.text === 'late steer note').length,
}));
"""
    )
    assert out["steerCount"] == 1


def test_in_place_retry_with_same_started_at_reopens_terminal_turn() -> None:
    """R5-2b: watchdog retries the same task_id in place (started_at unchanged,
    <= settledAt), snapshot shows status='running' with last_seq=125 > latch 115.
    The terminal view must reopen and stream the new delta."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 110,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 105 }],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
  events: [],
});
await p0;
await settle();
w.feed.applyEvent({
  seq: 215, thread_key: TK, kind: 'final', task_id: 'task_ingress_main',
  session_id: 'sess_main_1', specialist: 'main', created_at: '2026-12-16T16:40:10Z',
  payload: { text: 'crashed', started_at: '2026-12-16T16:40:00Z' },
});
const p1 = w.nav.reloadCurrent();
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST, latest_seq: 225,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 225, started_at: '2026-12-16T16:40:00Z', updated_at: '2026-12-16T16:40:20Z' }],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
  events: [
    { seq: 220, thread_key: TK, kind: 'state_sync', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', created_at: '2026-12-16T16:40:18Z', payload: { state: 'running', started_at: '2026-12-16T16:40:00Z' } },
    { seq: 225, thread_key: TK, kind: 'text_delta', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', created_at: '2026-12-16T16:40:20Z', payload: { step: 2, delta: 'retried output' } },
  ],
});
await p1;
await settle();
const u = w.feed.turns.get('task_ingress_main');
process.stdout.write(JSON.stringify({
  terminal: u.terminal,
  text: u.composeText(),
}));
"""
    )
    assert out["terminal"] is False
    assert "retried output" in out["text"]


def test_decision_prompt_with_bracket_and_newline_folds_into_parent_turn() -> None:
    """R5-3a: approval note containing ']' or a newline must still match
    DECISION_PROMPT_RE (aligned with session_state.js) and fold into the parent."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
const t1 = {
  task_id: 'U1', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'done', prompt: 'first question', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:39:31Z', first_seq: 10, last_seq: 15,
};
const t2 = {
  task_id: 'U2', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'running', prompt: '[Decision from web: 批准 [方案A]\\n继续执行]', sender: 'user',
  sender_specialist: '', parent_task_id: 'U1',
  created_at: '2026-12-16T16:40:00Z', first_seq: 16, last_seq: 18,
};
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 18,
  turns: [t1, t2],
  events: [],
});
await p0;
await settle();
process.stdout.write(JSON.stringify({
  folded: w.feed.turns.get('U2') === w.feed.turns.get('U1'),
}));
"""
    )
    assert out["folded"] is True


def test_decision_resume_folds_into_parent_task_id_not_latest_session_turn() -> None:
    """R5-3b: concurrent tasks in one session (D0 last_seq=80 done, D1 last_seq=30
    approval). D2 resumes D1 (parent_task_id='D1'); it must fold into D1, not D0."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
const d1 = {
  task_id: 'D1', session_id: 'S_coder', specialist: 'coder', kind: 'dispatch',
  status: 'need_decision', prompt: 'task one', sender: 'agent', sender_specialist: 'main',
  created_at: '2026-12-16T16:39:31Z', first_seq: 25, last_seq: 30,
};
const d0 = {
  task_id: 'D0', session_id: 'S_coder', specialist: 'coder', kind: 'dispatch',
  status: 'done', prompt: 'task zero', sender: 'agent', sender_specialist: 'main',
  created_at: '2026-12-16T16:39:40Z', first_seq: 70, last_seq: 80,
};
const d2 = {
  task_id: 'D2', session_id: 'S_coder', specialist: 'coder', kind: 'ingress',
  status: 'running', prompt: '[Decision from web: approve]', sender: 'user',
  sender_specialist: '', parent_task_id: 'D1',
  created_at: '2026-12-16T16:41:00Z', first_seq: 85, last_seq: 86,
};
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 86,
  turns: [d0, d1, d2],
  events: [],
});
await p0;
await settle();
const v0 = w.feed.turns.get('D0');
const v1 = w.feed.turns.get('D1');
const v2 = w.feed.turns.get('D2');
process.stdout.write(JSON.stringify({
  foldedToD1: v2 === v1,
  foldedToD0: v2 === v0,
  d0Prompt: v0.promptText,
}));
"""
    )
    assert out["foldedToD1"] is True
    assert out["foldedToD0"] is False
    assert out["d0Prompt"] == "task zero"


def test_compact_decision_fold_consumes_resume_latch_for_new_approval() -> None:
    """R5-3c: U1 was locally decided (awaitingResume latch set). A compact
    snapshot folds U2 (no task_started) into U1 and carries U2's new
    need_decision@23; folding must consume the resume latch so AP_NEW renders."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
const u1 = {
  task_id: 'U1', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'need_decision', prompt: 'first question', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:39:31Z', first_seq: 10, last_seq: 15,
};
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 15, turns: [u1],
  agents: [{ ...HIST.agents[0], session_id: 'S_main', task_id: 'U1', status: 'running' }],
  events: [
    { seq: 15, thread_key: TK, kind: 'need_decision', task_id: 'U1', session_id: 'S_main', specialist: 'main', payload: { approval_id: 'AP_OLD', text: 'first?' } },
  ],
});
await p0;
await settle();
w.feed.applyEvent({
  seq: 16, thread_key: TK, kind: 'state_sync', task_id: 'U1', session_id: 'S_main',
  specialist: 'main', payload: { state: 'decided', decision: 'approve' },
});
const p1 = w.nav.reloadCurrent();
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST, latest_seq: 23,
  turns: [
    { ...u1, status: 'done', last_seq: 20 },
    {
      task_id: 'U2', session_id: 'S_main', specialist: 'main', kind: 'ingress',
      status: 'need_decision', prompt: '[Decision from web: approve]', sender: 'user',
      sender_specialist: '', parent_task_id: 'U1',
      created_at: '2026-12-16T16:40:00Z', first_seq: 21, last_seq: 23,
    },
  ],
  agents: [{ ...HIST.agents[0], session_id: 'S_main', task_id: 'U2', status: 'running' }],
  events: [
    { seq: 23, thread_key: TK, kind: 'need_decision', task_id: 'U2', session_id: 'S_main', specialist: 'main', payload: { approval_id: 'AP_NEW', text: 'second?' } },
  ],
});
await p1;
await settle();
const v = w.feed.turns.get('U2');
process.stdout.write(JSON.stringify({
  folded: v === w.feed.turns.get('U1'),
  approvalId: v?.approval?.id || null,
}));
"""
    )
    assert out["folded"] is True
    assert out["approvalId"] == "AP_NEW"


def test_has_rendered_task_prompt_handles_real_nodelist_without_some() -> None:
    """R6-1: real DOM querySelectorAll returns a NodeList (no .some method).
    Cold open + revalidate hydrating a consult peer line must not throw."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const origQsa = w.feed.feedEl.ownerDocument.createElement('div').querySelectorAll;
const asNodeList = (root) => {
  const orig = root.querySelectorAll.bind(root);
  root.querySelectorAll = (sel) => {
    const arr = orig(sel);
    const nl = { length: arr.length, item: (i) => arr[i] || null, [Symbol.iterator]: () => arr[Symbol.iterator]() };
    arr.forEach((el, i) => { nl[i] = el; });
    return nl;
  };
};
const consultTurn = {
  task_id: 'C1', session_id: 'S_coder', specialist: 'coder', kind: 'consult',
  status: 'done', prompt: 'Review this diff', sender: 'consult', sender_specialist: 'coder',
  created_at: '2026-12-16T16:41:00Z', first_seq: 201, last_seq: 202,
};
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 202,
  turns: [consultTurn],
  agents: [{ ...HIST.agents[0], session_id: 'S_coder', task_id: 'C1', status: 'done', specialist: 'coder' }],
  events: [
    { seq: 201, thread_key: TK, kind: 'task_started', task_id: 'C1', session_id: 'S_coder', specialist: 'coder', payload: { kind: 'consult', prompt: 'Review this diff', sender: 'consult', sender_specialist: 'coder' } },
  ],
});
await p0;
await settle();
for (const v of new Set(w.feed.turns.values())) asNodeList(v.root);
const view = w.feed.turns.get('C1');
let threw = '';
let matched = false;
try {
  matched = w.feed.hasRenderedTaskPrompt(view, 'C1');
} catch (err) {
  threw = String(err);
}
process.stdout.write(JSON.stringify({ threw, matched }));
"""
    )
    assert out["threw"] == ""
    assert out["matched"] is True


def test_cross_step_repeated_prefix_is_not_stripped() -> None:
    """R6-2a: step 1 output 'OK'; step 2 legitimately starts with 'OK' ('OK, next').
    A per-step compacted snapshot delta for step 2 must NOT strip step 1's 'OK'."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 210,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 205 }],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
  events: [],
});
await p0;
await settle();
w.feed.applyEvent({
  seq: 212, thread_key: TK, kind: 'text_delta', task_id: 'task_ingress_main',
  session_id: 'sess_main_1', specialist: 'main',
  payload: { step: 1, delta: 'OK' },
});
const p1 = w.nav.reloadCurrent();
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST, latest_seq: 220,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 214 }],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
  events: [
    { seq: 214, thread_key: TK, kind: 'text_delta', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { step: 2, delta: 'OK, next', first_seq: 213 } },
  ],
});
await p1;
await settle();
const u = w.feed.turns.get('task_ingress_main');
process.stdout.write(JSON.stringify({ text: u.composeText() }));
"""
    )
    assert out["text"] == "OK\n\nOK, next"


def test_interrupted_multi_attempt_deltas_preserve_attempt_boundary() -> None:
    """R6-2b: attempt 1 outputs 'Let me check', retry attempt 2 outputs '42', turn
    ends interrupted (no final.text). Compacted history must keep per-attempt
    deltas (with attempt metadata) so replay never duplicates attempt 1."""
    from types import SimpleNamespace

    from nika.contracts import OutputEvent, OutputEventKind, TaskStatus
    from nika.runtime.events import _event_wire_dict
    from nika.runtime.history_view import HISTORY_CACHE, merge_windowed_events

    tk, tid, sid = "web:r6_retry", "t_r6_retry", "s_r6_retry"

    def _ev(seq: int, kind: OutputEventKind, payload: dict) -> OutputEvent:
        return OutputEvent(
            seq=seq, thread_key=tk, task_id=tid, session_id=sid,
            specialist="main", kind=kind, payload=payload,
            created_at="2026-12-16T16:40:00Z",
        )

    raw = [
        _ev(10, "task_started", {"prompt": "q", "kind": "ingress", "status": "running"}),
        _ev(11, "text_delta", {"step": 1, "attempt": 1, "delta": "Let me check"}),
        _ev(12, "step", {"step": 1, "status": "retry", "attempt": 2}),
        _ev(13, "text_delta", {"step": 1, "attempt": 2, "delta": "42"}),
    ]
    task = SimpleNamespace(
        task_id=tid, status=TaskStatus.INTERRUPTED, updated_at="2026-12-16T16:41:00Z"
    )
    HISTORY_CACHE.clear()
    wire = merge_windowed_events([task], raw)
    deltas = [e for e in wire if e["kind"] == "text_delta"]
    out = _run_node(
        _HARNESS
        + f"""
const w = makeWorld();
const live = {json.dumps([_event_wire_dict(e) for e in raw])};
for (const ev of live) w.feed.applyEvent(ev);
w.feed.applyHistory([{{
  task_id: {json.dumps(tid)}, session_id: {json.dumps(sid)}, specialist: 'main', kind: 'ingress',
  status: 'interrupted', prompt: 'q', first_seq: 10, last_seq: 13,
}}], {json.dumps(deltas)}, {{ historicalOnly: true, backfillOpen: true }});
const v = w.feed.turns.get({json.dumps(tid)});
process.stdout.write(JSON.stringify({{ text: v.composeText() }}));
"""
    )
    assert len(deltas) == 2
    assert [d["payload"].get("attempt") for d in deltas] == [1, 2]
    assert out["text"].count("Let me check") == 1
    assert "42" in out["text"]


def test_sse_replay_of_snapshot_settled_error_is_idempotent() -> None:
    """R6-3a: snapshot replays error@215 and settles the view (lastSeq=215);
    a subsequent live SSE replay of error@215 must not append a second err-box."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 210,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 205 }],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
  events: [],
});
await p0;
await settle();
const es = w.sseSources.filter((s) => !s.closed).at(-1);
const snap = {
  ...HIST, latest_seq: 215,
  turns: [{ ...HIST.turns[0], status: 'failed', last_seq: 215 }],
  agents: [{ ...HIST.agents[0], status: 'failed' }, ...HIST.agents.slice(1)],
  events: [
    { seq: 215, thread_key: TK, kind: 'error', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { error: 'boom', retryable: true } },
  ],
};
const p1 = w.nav.reloadCurrent();
w.pendingHist[w.pendingHist.length - 1].resolve(snap);
await p1;
await settle();
const es2 = w.sseSources.filter((s) => !s.closed).at(-1);
es2.onmessage({
  data: JSON.stringify({
    seq: 215, thread_key: TK, kind: 'error', task_id: 'task_ingress_main',
    session_id: 'sess_main_1', specialist: 'main',
    payload: { error: 'boom', retryable: true },
  }),
});
await settle();
const u = w.feed.turns.get('task_ingress_main');
process.stdout.write(JSON.stringify({
  errBoxes: u.root.querySelectorAll('.err-box').length,
}));
"""
    )
    assert out["errBoxes"] == 1


def test_reconcile_history_updates_delta_watermark_against_merged_sse_suffix() -> None:
    """R6-3b: reconcileHistory applies compacted delta seq=230 'Hello world!';
    a straddling merged SSE frame (seq=230, first_seq=211, delta=' world!')
    must be deduped via historyAppliedSeq / rendered suffix, not appended."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const u = w.feed.ensureTurn('T_R6', 'main', 'sess_main_1');
u.ingestDelta('Hello', 1);
w.feed.reconcileHistory({
  latest_seq: 230,
  turns: [{ task_id: 'T_R6', session_id: 'sess_main_1', specialist: 'main', kind: 'ingress', status: 'running', prompt: 'q', first_seq: 210, last_seq: 230 }],
  events: [
    { seq: 230, thread_key: TK, kind: 'text_delta', task_id: 'T_R6', session_id: 'sess_main_1', specialist: 'main', payload: { step: 1, delta: 'Hello world!' } },
  ],
  has_more_turns: false,
}, {});
const histSeq = u.historyAppliedSeq;
w.feed.applyEvent({
  seq: 230, thread_key: TK, kind: 'text_delta', task_id: 'T_R6',
  session_id: 'sess_main_1', specialist: 'main',
  payload: { step: 1, delta: ' world!', first_seq: 211 },
});
process.stdout.write(JSON.stringify({ histSeq, text: u.composeText() }));
"""
    )
    assert out["histSeq"] == 230
    assert out["text"] == "Hello world!"


def test_consult_peer_input_line_appears_in_prompt_navigator_peer_list() -> None:
    """R6-4: consult_peer renders .peer-input-line (not userInputs / dispatchCard).
    PromptNavigator must index it under the peer section and jump/highlight it."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const consultTurn = {
  task_id: 'C1', session_id: 'S_coder', specialist: 'coder', kind: 'consult',
  status: 'done', prompt: 'Review this diff carefully', sender: 'consult', sender_specialist: 'coder',
  created_at: '2026-12-16T16:41:00Z', first_seq: 201, last_seq: 202,
};
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 202,
  turns: [consultTurn],
  agents: [{ ...HIST.agents[0], session_id: 'S_coder', task_id: 'C1', status: 'done', specialist: 'coder' }],
  events: [
    { seq: 201, thread_key: TK, kind: 'task_started', task_id: 'C1', session_id: 'S_coder', specialist: 'coder', payload: { kind: 'consult', prompt: 'Review this diff carefully', sender: 'consult', sender_specialist: 'coder' } },
  ],
});
await p0;
await settle();
w.agentBar.focus = 'coder';
w.feed.applyFilter();
w.promptNav.sync(w.feed);
w.promptNav.togglePeer();
const peerTexts = w.promptNav.peerItems.map((it) => it.input.text);
const peerHidden = w.promptNav.peerSection.classList.contains('hidden');
const listBtns = w.promptNav.peerList.children.length;
if (listBtns > 0) w.promptNav.peerList.children[0].onclick();
const flashedCls = w.promptNav.flashedEl?.className || '';
process.stdout.write(JSON.stringify({ peerTexts, peerHidden, listBtns, flashedCls }));
"""
    )
    assert out["peerHidden"] is False
    assert out["peerTexts"] == ["Review this diff carefully"]
    assert out["listBtns"] == 1
    assert "is-prompt-anchor-target" in out["flashedCls"]


def test_interrupted_multistep_single_attempt_compaction_aligns_full_text() -> None:
    """R7-1a: step 1 'First.' (attempt=1), step 2 'Sec' (attempt=1, counter resets
    per model step), missed 'ond.', turn interrupted. Compacted multi-step delta
    carrying first_seq must align against the full rendered text."""
    from types import SimpleNamespace

    from nika.contracts import OutputEvent, OutputEventKind, TaskStatus
    from nika.runtime.history_view import HISTORY_CACHE, merge_windowed_events

    tk, tid, sid = "web:r7_multi", "t_r7_multi", "s_r7_multi"

    def _ev(seq: int, kind: OutputEventKind, payload: dict) -> OutputEvent:
        return OutputEvent(
            seq=seq, thread_key=tk, task_id=tid, session_id=sid,
            specialist="main", kind=kind, payload=payload,
            created_at="2026-12-16T16:40:00Z",
        )

    raw = [
        _ev(20, "task_started", {"prompt": "q", "kind": "ingress", "status": "running"}),
        _ev(22, "text_delta", {"step": 1, "attempt": 1, "delta": "First."}),
        _ev(24, "text_delta", {"step": 2, "attempt": 1, "delta": "Sec"}),
        _ev(25, "text_delta", {"step": 2, "attempt": 1, "delta": "ond."}),
    ]
    task = SimpleNamespace(
        task_id=tid, status=TaskStatus.INTERRUPTED, updated_at="2026-12-16T16:41:00Z"
    )
    HISTORY_CACHE.clear()
    wire = merge_windowed_events([task], raw)
    deltas = [e for e in wire if e["kind"] == "text_delta"]
    live_wire = [
        {
            "seq": e.seq, "thread_key": tk, "task_id": tid, "session_id": sid,
            "specialist": "main", "kind": e.kind, "payload": dict(e.payload),
        }
        for e in raw[:3]
    ]
    out = _run_node(
        _HARNESS
        + f"""
const w = makeWorld();
for (const ev of {json.dumps(live_wire)}) w.feed.applyEvent(ev);
w.feed.applyHistory([{{
  task_id: {json.dumps(tid)}, session_id: {json.dumps(sid)}, specialist: 'main', kind: 'ingress',
  status: 'interrupted', prompt: 'q', first_seq: 20, last_seq: 25,
}}], {json.dumps(deltas)}, {{ historicalOnly: true, backfillOpen: true }});
const v = w.feed.turns.get({json.dumps(tid)});
process.stdout.write(JSON.stringify({{ text: v.composeText(), deltas: {json.dumps(deltas)} }}));
"""
    )
    assert out["text"] == "First.\n\nSecond."


def test_interleaved_step_attempts_compact_in_monotonic_seq_order() -> None:
    """R7-1b: step 1 attempt 1 (seq 11) -> retry -> step 1 attempt 2 (seq 13) ->
    step 2 attempt 1 (seq 15). Compaction must not merge seq 11 & 15 ahead of 13."""
    from types import SimpleNamespace

    from nika.contracts import OutputEvent, OutputEventKind, TaskStatus
    from nika.runtime.history_view import HISTORY_CACHE, merge_windowed_events

    tk, tid, sid = "web:r7_order", "t_r7_order", "s_r7_order"

    def _ev(seq: int, kind: OutputEventKind, payload: dict) -> OutputEvent:
        return OutputEvent(
            seq=seq, thread_key=tk, task_id=tid, session_id=sid,
            specialist="main", kind=kind, payload=payload,
            created_at="2026-12-16T16:40:00Z",
        )

    raw = [
        _ev(10, "task_started", {"prompt": "q", "kind": "ingress", "status": "running"}),
        _ev(11, "text_delta", {"step": 1, "attempt": 1, "delta": "Let me check"}),
        _ev(12, "step", {"step": 1, "status": "retry", "attempt": 2}),
        _ev(13, "text_delta", {"step": 1, "attempt": 2, "delta": "42"}),
        _ev(15, "text_delta", {"step": 2, "attempt": 1, "delta": " is the answer"}),
    ]
    task = SimpleNamespace(
        task_id=tid, status=TaskStatus.INTERRUPTED, updated_at="2026-12-16T16:41:00Z"
    )
    HISTORY_CACHE.clear()
    wire = merge_windowed_events([task], raw)
    deltas = [e for e in wire if e["kind"] == "text_delta"]
    out = _run_node(
        _HARNESS
        + f"""
const w = makeWorld();
w.feed.applyHistory([{{
  task_id: {json.dumps(tid)}, session_id: {json.dumps(sid)}, specialist: 'main', kind: 'ingress',
  status: 'interrupted', prompt: 'q', first_seq: 10, last_seq: 15,
}}], {json.dumps(deltas)}, {{}});
const v = w.feed.turns.get({json.dumps(tid)});
process.stdout.write(JSON.stringify({{ text: v.composeText() }}));
"""
    )
    assert [d["seq"] for d in deltas] == sorted(d["seq"] for d in deltas)
    assert out["text"] == "Let me check42\n\n is the answer"


def test_reconcile_history_applies_late_steer_and_attachment_on_terminal_turn() -> None:
    """R7-2: reconcileHistory must allow the same late terminal-turn events
    (steered / attachment / provenance) that applyEvent allows."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const u = w.feed.ensureTurn('T_R7', 'main', 'sess_main_1');
w.feed.applyEvent({
  seq: 215, thread_key: TK, kind: 'final', task_id: 'T_R7',
  session_id: 'sess_main_1', specialist: 'main', payload: { text: 'done' },
});
w.feed.reconcileHistory({
  latest_seq: 221,
  turns: [{ task_id: 'T_R7', session_id: 'sess_main_1', specialist: 'main', kind: 'ingress', status: 'done', prompt: 'q', first_seq: 210, last_seq: 221 }],
  events: [
    { seq: 220, thread_key: TK, kind: 'state_sync', task_id: 'T_R7', session_id: 'sess_main_1', specialist: 'main', payload: { state: 'steered', text: 'late note' } },
    { seq: 221, thread_key: TK, kind: 'attachment', task_id: 'T_R7', session_id: 'sess_main_1', specialist: 'main', payload: { url: 'https://example.com/a.png', filename: 'a.png' } },
  ],
  has_more_turns: false,
}, {});
process.stdout.write(JSON.stringify({
  steers: u.userInputs.filter((i) => i.isSteer && i.text === 'late note').length,
  attachments: u.root.querySelectorAll('.att-out').length,
}));
"""
    )
    assert out["steers"] == 1
    assert out["attachments"] == 1


def test_dispatch_card_stays_in_peer_nav_after_decision_child_folds() -> None:
    """R7-3: folding [Decision from web: ...] T2 into dispatch T1 must not
    overwrite T1's peer source role or drop T1 from PromptNavigator peer list."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const t1 = {
  task_id: 'D1', session_id: 'S_coder', specialist: 'coder', kind: 'dispatch',
  status: 'need_decision', prompt: 'implement feature X', sender: 'agent', sender_specialist: 'main',
  created_at: '2026-12-16T16:39:31Z', first_seq: 25, last_seq: 30,
  dispatch: { goal: 'implement feature X', mode: 'async' },
};
const t2 = {
  task_id: 'D2', session_id: 'S_coder', specialist: 'coder', kind: 'ingress',
  status: 'running', prompt: '[Decision from web: approve]', sender: 'user',
  sender_specialist: '', parent_task_id: 'D1',
  created_at: '2026-12-16T16:41:00Z', first_seq: 35, last_seq: 36,
};
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 36, turns: [t1, t2],
  agents: [{ ...HIST.agents[0], session_id: 'S_coder', task_id: 'D1', status: 'running', specialist: 'coder' }],
  events: [],
});
await p0;
await settle();
w.promptNav.sync(w.feed);
const view = w.feed.turns.get('D1');
const peerTextsCold = w.promptNav.peerItems.map((it) => it.input.text);
const p1 = w.nav.reloadCurrent();
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST, latest_seq: 36, turns: [t1, t2],
  agents: [{ ...HIST.agents[0], session_id: 'S_coder', task_id: 'D1', status: 'running', specialist: 'coder' }],
  events: [],
});
await p1;
await settle();
w.promptNav.sync(w.feed);
process.stdout.write(JSON.stringify({
  folded: w.feed.turns.get('D2') === view,
  hasCard: Boolean(view.dispatchCard),
  sourceRole: view.source?.role,
  peerTextsCold,
  peerTextsWarm: w.promptNav.peerItems.map((it) => it.input.text),
}));
"""
    )
    assert out["folded"] is True
    assert out["hasCard"] is True
    assert out["peerTextsCold"] == ["implement feature X"]
    assert out["peerTextsWarm"] == ["implement feature X"]


def test_same_second_older_paginated_turn_not_pruned_by_tail_refresh() -> None:
    """R7-4: U1 (seq 10) and U2 (seq 20) share created_at to the second. A tail
    snapshot starting at U2 must treat U1 (firstSeq 10 < 20) as older and keep it."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const mk = (id, fs, ls, ca, prompt) => ({
  task_id: id, session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'done', prompt, sender: 'user', sender_specialist: '',
  created_at: ca, updated_at: ca, completed_at: ca, first_seq: fs, last_seq: ls,
});
const u1 = mk('U1', 10, 15, '2026-12-16T16:40:00Z', 'first same-second');
const u2 = mk('U2', 20, 25, '2026-12-16T16:40:00Z', 'second same-second');
const u3 = mk('U3', 30, 35, '2026-12-16T16:40:01Z', 'third next-second');
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 25, turns: [u1, u2], has_more_turns: false, events: [],
});
await p0;
await settle();
const p1 = w.nav.reloadCurrent();
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST, latest_seq: 35, turns: [u2, u3], has_more_turns: false, events: [],
});
await p1;
await settle();
w.promptNav.sync(w.feed);
process.stdout.write(JSON.stringify({
  keptU1: w.feed.turns.has('U1'),
  navTexts: w.promptNav.items.map((it) => it.input.text),
}));
"""
    )
    assert out["keptU1"] is True
    assert "first same-second" in out["navTexts"]


def test_pinned_ancient_active_turn_does_not_prune_paginated_older_turns() -> None:
    """R8-1: backend pins an ancient active turn T1 at the head of the tail
    window [T1, T6, T7]; paginated T2/T3 (between T1 and T6) must not be pruned."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const mk = (id, fs, ls, ca, st) => ({
  task_id: id, session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: st, prompt: 'prompt ' + id, sender: 'user', sender_specialist: '',
  created_at: ca, updated_at: ca, first_seq: fs, last_seq: ls,
});
const t1 = mk('T1', 10, 15, '2026-12-16T10:00:00Z', 'need_decision');
const t2 = mk('T2', 20, 25, '2026-12-16T10:05:00Z', 'done');
const t3 = mk('T3', 30, 35, '2026-12-16T10:06:00Z', 'done');
const t6 = mk('T6', 60, 65, '2026-12-16T10:30:00Z', 'done');
const t7 = mk('T7', 70, 75, '2026-12-16T10:31:00Z', 'running');
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 35, turns: [t1, t2, t3], has_more_turns: true, events: [],
});
await p0;
await settle();
const p1 = w.nav.reloadCurrent();
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST, latest_seq: 75, turns: [t1, t6, t7], has_more_turns: true, events: [],
});
await p1;
await settle();
process.stdout.write(JSON.stringify({
  keptT2: w.feed.turns.has('T2'),
  keptT3: w.feed.turns.has('T3'),
}));
"""
    )
    assert out["keptT2"] is True
    assert out["keptT3"] is True


def test_partially_overlapping_merged_sse_delta_appends_only_unseen_suffix() -> None:
    """R8-2: snapshot applied delta seq=25 'Hello world'; SSE merged frame
    (seq=26, first_seq=16, delta=' world!') overlaps mid-string and must only
    append the unseen tail '!'."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 225,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 225 }],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
  events: [
    { seq: 225, thread_key: TK, kind: 'text_delta', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { step: 1, delta: 'Hello world', first_seq: 210 } },
  ],
});
await p0;
await settle();
w.feed.applyEvent({
  seq: 226, thread_key: TK, kind: 'text_delta', task_id: 'task_ingress_main',
  session_id: 'sess_main_1', specialist: 'main',
  payload: { step: 1, delta: ' world!', first_seq: 216 },
});
const u = w.feed.turns.get('task_ingress_main');
process.stdout.write(JSON.stringify({ text: u.composeText() }));
"""
    )
    assert out["text"] == "Hello world!"


def test_same_step_retry_attempts_keep_trailing_newline_on_compaction() -> None:
    """R8-3: attempt 1 'Checking...\\n' then retry attempt 2 'Retrying...\\n' in
    the same step; compaction + replay must not glue them without the newline."""
    from types import SimpleNamespace

    from nika.contracts import OutputEvent, OutputEventKind, TaskStatus
    from nika.runtime.history_view import HISTORY_CACHE, merge_windowed_events

    tk, tid, sid = "web:r8_nl", "t_r8_nl", "s_r8_nl"

    def _ev(seq: int, kind: OutputEventKind, payload: dict) -> OutputEvent:
        return OutputEvent(
            seq=seq, thread_key=tk, task_id=tid, session_id=sid,
            specialist="main", kind=kind, payload=payload,
            created_at="2026-12-16T16:40:00Z",
        )

    raw = [
        _ev(10, "task_started", {"prompt": "q", "kind": "ingress", "status": "running"}),
        _ev(11, "text_delta", {"step": 1, "attempt": 1, "delta": "Checking...\n"}),
        _ev(12, "step", {"step": 1, "status": "retry", "attempt": 2}),
        _ev(13, "text_delta", {"step": 1, "attempt": 2, "delta": "Retrying...\n"}),
    ]
    task = SimpleNamespace(
        task_id=tid, status=TaskStatus.INTERRUPTED, updated_at="2026-12-16T16:41:00Z"
    )
    HISTORY_CACHE.clear()
    wire = merge_windowed_events([task], raw)
    deltas = [e for e in wire if e["kind"] == "text_delta"]
    out = _run_node(
        _HARNESS
        + f"""
const w = makeWorld();
w.feed.applyHistory([{{
  task_id: {json.dumps(tid)}, session_id: {json.dumps(sid)}, specialist: 'main', kind: 'ingress',
  status: 'interrupted', prompt: 'q', first_seq: 10, last_seq: 13,
}}], {json.dumps(deltas)}, {{}});
const v = w.feed.turns.get({json.dumps(tid)});
process.stdout.write(JSON.stringify({{ text: v.composeText() }}));
"""
    )
    assert out["text"] == "Checking...\nRetrying...\n"


def test_reconcile_history_claims_optimistic_steer_without_duplicate() -> None:
    """R8-4: an unclaimed optimistic steer line must be claimed by steered echo
    during reconcileHistory just as in applyHistory."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 210,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 205 }],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
  events: [],
});
await p0;
await settle();
w.feed.appendUserMessage('add tests', 'task_ingress_main', { isSteer: true, specialist: 'main' });
w.feed.reconcileHistory({
  latest_seq: 230,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 230 }],
  events: [
    { seq: 230, thread_key: TK, kind: 'state_sync', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { state: 'steered', text: 'add tests' } },
  ],
  has_more_turns: false,
}, {});
const u = w.feed.turns.get('task_ingress_main');
process.stdout.write(JSON.stringify({
  steers: u.userInputs.filter((i) => i.isSteer && i.text === 'add tests').length,
}));
"""
    )
    assert out["steers"] == 1


def test_decision_child_with_missing_parent_id_does_not_fold_into_unrelated_turn() -> None:
    """R8-5: D2 has an explicit parent_task_id that is outside the current
    window; it must render standalone rather than folding into concurrent D0."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const d0 = {
  task_id: 'D0', session_id: 'S_coder', specialist: 'coder', kind: 'dispatch',
  status: 'done', prompt: 'task zero', sender: 'agent', sender_specialist: 'main',
  created_at: '2026-12-16T16:39:40Z', first_seq: 70, last_seq: 80,
};
const d2 = {
  task_id: 'D2', session_id: 'S_coder', specialist: 'coder', kind: 'ingress',
  status: 'running', prompt: '[Decision from web: approve]', sender: 'user',
  sender_specialist: '', parent_task_id: 'D1_OUTSIDE_WINDOW',
  created_at: '2026-12-16T16:41:00Z', first_seq: 85, last_seq: 86,
};
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 86, turns: [d0, d2], events: [],
});
await p0;
await settle();
const v0 = w.feed.turns.get('D0');
const v2 = w.feed.turns.get('D2');
process.stdout.write(JSON.stringify({
  separate: v2 !== v0,
  d0Prompt: v0.promptText,
}));
"""
    )
    assert out["separate"] is True
    assert out["d0Prompt"] == "task zero"


def test_epoch_switch_with_per_turn_seq_regression_triggers_full_reload() -> None:
    """R8-6: server switched to a new DB epoch (E2) whose head cursor (601) is
    higher than E1's 500, but an existing view's turn regressed 490 -> 300."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('E1');
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, epoch: 'E1', latest_seq: 500,
  turns: [{ ...HIST.turns[0], task_id: 'U_OLD_DB', prompt: 'old db prompt', first_seq: 480, last_seq: 490 }],
  events: [],
});
await p0;
await settle();
w.session.noteSeq(500);
const oldView = w.feed.turns.get('U_OLD_DB');
const p1 = w.nav.reloadCurrent();
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST, epoch: 'E2', latest_seq: 601,
  turns: [{ ...HIST.turns[0], task_id: 'U_OLD_DB', prompt: 'new db prompt', first_seq: 290, last_seq: 300 }],
  events: [],
});
await p1;
await settle();
const newView = w.feed.turns.get('U_OLD_DB');
process.stdout.write(JSON.stringify({
  replaced: newView !== oldView,
  lastSeq: newView?.lastSeq || 0,
}));
"""
    )
    assert out["replaced"] is True
    assert out["lastSeq"] == 300


def test_partial_overlap_does_not_swallow_repeated_step3_text() -> None:
    """R9-1: step 1 'OK', step 2 'OK' -> _rawText 'OK\\n\\nOK'. Step 3 legitimately
    outputs 'OK' (SSE frame seq=224, first_seq=222, delta='OK'); partial-overlap
    dedup must not match against the whole-turn _rawText and swallow step 3."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 220,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 220 }],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
  events: [],
});
await p0;
await settle();
w.feed.applyEvent({
  seq: 221, thread_key: TK, kind: 'text_delta', task_id: 'task_ingress_main',
  session_id: 'sess_main_1', specialist: 'main',
  payload: { step: 2, attempt: 1, delta: 'OK' },
});
w.feed.applyEvent({
  seq: 224, thread_key: TK, kind: 'step', task_id: 'task_ingress_main',
  session_id: 'sess_main_1', specialist: 'main',
  payload: { step: 3, attempt: 1, status: 'running' },
});
const before = w.feed.turns.get('task_ingress_main').composeText();
w.feed.applyEvent({
  seq: 225, thread_key: TK, kind: 'text_delta', task_id: 'task_ingress_main',
  session_id: 'sess_main_1', specialist: 'main',
  payload: { step: 3, attempt: 1, delta: 'OK', first_seq: 221 },
});
const u = w.feed.turns.get('task_ingress_main');
process.stdout.write(JSON.stringify({ before, text: u.composeText() }));
"""
    )
    assert out["before"] == "OK"
    # After step 2 + step 3 both rendering 'OK', both step texts must remain.
    assert out["text"] == "OK\n\nOK"


def test_sliding_window_pagination_pruned_as_ghost_regression() -> None:
    """R9-2: T1..T65 thread; user paginated T1..T20 then tail slid to T26..T65.
    Merged snapshot [T1..T20, T26..T65] must NOT prune already-loaded T21..T25."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const mk = (n) => ({
  task_id: 'T' + n, session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'done', prompt: 'p' + n, sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:' + String(Math.floor(n / 2)).padStart(2, '0') + ':' + (n % 2 ? '30' : '00') + 'Z',
  updated_at: '2026-12-16T16:' + String(Math.floor(n / 2)).padStart(2, '0') + ':' + (n % 2 ? '30' : '00') + 'Z',
  first_seq: n * 10, last_seq: n * 10 + 5,
});
const early = [];
for (let n = 1; n <= 25; n++) early.push(mk(n));
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({ ...HIST, latest_seq: 255, turns: early, has_more_turns: true, events: [] });
await p0;
await settle();
// Simulate a merged withEarlier snapshot: earlier page [T1..T20] + fresh tail [T26..T65].
const merged = [];
for (let n = 1; n <= 20; n++) merged.push(mk(n));
for (let n = 26; n <= 65; n++) merged.push(mk(n));
const tailIds = [];
for (let n = 26; n <= 65; n++) tailIds.push('T' + n);
w.feed.applyHistory(merged, [], {
  historicalOnly: true, backfillOpen: true, hasMoreTurns: true, latestSeq: 655,
  tailTurnIds: tailIds,
});
process.stdout.write(JSON.stringify({
  keptT21: w.feed.turns.has('T21'),
  keptT25: w.feed.turns.has('T25'),
  keptT65: w.feed.turns.has('T65'),
}));
"""
    )
    assert out["keptT21"] is True
    assert out["keptT25"] is True
    assert out["keptT65"] is True


def test_folded_approval_epoch_restart_does_not_force_reset() -> None:
    """R9-3: T1@20 + resumed child T2@45 share one folded view (lastSeq=45).
    After an epoch restart (same SQLite, seq unchanged), per-turn rewind check
    must compare max(last_seq) across all task_ids mapped to the view."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('E1');
const t1 = {
  task_id: 'T1', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'done', prompt: 'first', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:00:00Z', first_seq: 15, last_seq: 20,
};
const t2 = {
  task_id: 'T2', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'done', prompt: '[Decision from web: approve]', sender: 'user',
  sender_specialist: '', parent_task_id: 'T1',
  created_at: '2026-12-16T16:01:00Z', first_seq: 40, last_seq: 45,
};
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({ ...HIST, epoch: 'E1', latest_seq: 45, turns: [t1, t2], events: [] });
await p0;
await settle();
const view = w.feed.turns.get('T1');
const folded = w.feed.turns.get('T2') === view;
threadStore.adoptEpoch('E2');
const p1 = w.nav.reloadCurrent();
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST, epoch: 'E2', latest_seq: 60, turns: [t1, t2], events: [],
});
await p1;
await settle();
process.stdout.write(JSON.stringify({
  folded,
  sameView: w.feed.turns.get('T1') === view,
  domReady: w.feed.domReady,
}));
"""
    )
    assert out["folded"] is True
    assert out["sameView"] is True
    assert out["domReady"] is True


def test_compacted_multistep_block_preserves_first_seq_and_step_prefix() -> None:
    """R9-4: backend compaction keeps first_seq for merged deltas; replay must
    not strip a legitimate step-2 prefix 'OK' from a cross-step merged block."""
    from types import SimpleNamespace

    from nika.contracts import OutputEvent, OutputEventKind, TaskStatus
    from nika.runtime.history_view import HISTORY_CACHE, merge_windowed_events

    tk, tid, sid = "web:r9_fs", "t_r9_fs", "s_r9_fs"

    def _ev(seq: int, kind: OutputEventKind, payload: dict) -> OutputEvent:
        return OutputEvent(
            seq=seq, thread_key=tk, task_id=tid, session_id=sid,
            specialist="main", kind=kind, payload=payload,
            created_at="2026-12-16T16:40:00Z",
        )

    raw = [
        _ev(10, "task_started", {"prompt": "q", "kind": "ingress", "status": "running"}),
        _ev(11, "text_delta", {"step": 1, "attempt": 1, "delta": "First."}),
        _ev(13, "text_delta", {"step": 2, "attempt": 1, "delta": "OK"}),
        _ev(14, "text_delta", {"step": 2, "attempt": 1, "delta": "\n\nNext"}),
    ]
    task = SimpleNamespace(
        task_id=tid, status=TaskStatus.INTERRUPTED, updated_at="2026-12-16T16:41:00Z"
    )
    HISTORY_CACHE.clear()
    wire = merge_windowed_events([task], raw)
    deltas = [e for e in wire if e["kind"] == "text_delta"]
    assert deltas[0]["payload"].get("first_seq") == 11
    assert deltas[1]["payload"].get("first_seq") == 13
    out = _run_node(
        _HARNESS
        + f"""
const w = makeWorld();
w.feed.applyHistory([{{
  task_id: {json.dumps(tid)}, session_id: {json.dumps(sid)}, specialist: 'main', kind: 'ingress',
  status: 'interrupted', prompt: 'q', first_seq: 10, last_seq: 14,
}}], {json.dumps(deltas)}, {{}});
const v = w.feed.turns.get({json.dumps(tid)});
process.stdout.write(JSON.stringify({{ text: v.composeText() }}));
"""
    )
    assert out["text"] == "First.\n\nOK\n\nNext"


def test_merged_task_deltas_preserves_ttft_and_extra_payload_fields() -> None:
    """R9-extra: compacting deltas must keep non-delta payload fields such as
    ttft_ms / turn_ttft_ms instead of rebuilding a minimal payload."""
    from nika.contracts import OutputEvent, OutputEventKind
    from nika.runtime.history_view import compact_history_events

    def _ev(seq: int, kind: OutputEventKind, payload: dict) -> OutputEvent:
        return OutputEvent(
            seq=seq, thread_key="web:t", task_id="t1", session_id="s1",
            specialist="main", kind=kind, payload=payload,
            created_at="2026-12-16T16:40:00Z",
        )

    compacted = compact_history_events([
        _ev(10, "text_delta", {"step": 1, "delta": "Hel", "ttft_ms": 120, "turn_ttft_ms": 95}),
        _ev(11, "text_delta", {"step": 1, "delta": "lo"}),
    ])
    deltas = [e for e in compacted if e.kind == "text_delta"]
    assert len(deltas) == 1
    assert deltas[0].payload["delta"] == "Hello"
    assert deltas[0].payload.get("ttft_ms") == 120
    assert deltas[0].payload.get("turn_ttft_ms") == 95


def test_folded_resumed_view_partial_sse_overlap_dedups_via_attempt_prefix() -> None:
    """R9-extra: in a folded approval view (T1+T2 share one view), T2's delta
    is not at the tail of _rawText; overlap dedup must still work via the
    (task, attempt, step) appliedDeltaByStep prefix."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const t1 = {
  task_id: 'T1', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'need_decision', prompt: 'first ask', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:39:31Z', first_seq: 210, last_seq: 215,
};
const t2 = {
  task_id: 'T2', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'running', prompt: '[Decision from web: approve]', sender: 'user',
  sender_specialist: '', parent_task_id: 'T1',
  created_at: '2026-12-16T16:40:00Z', first_seq: 216, last_seq: 221,
};
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 225,
  turns: [t1, t2],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
  events: [
    { seq: 221, thread_key: TK, kind: 'text_delta', task_id: 'T2', session_id: 'S_main', specialist: 'main', payload: { step: 1, attempt: 1, delta: 'Hello world', first_seq: 216 } },
  ],
});
await p0;
await settle();
const v = w.feed.turns.get('T2');
const folded = v === w.feed.turns.get('T1');
w.feed.applyEvent({
  seq: 226, thread_key: TK, kind: 'text_delta', task_id: 'T2',
  session_id: 'S_main', specialist: 'main',
  payload: { step: 1, attempt: 1, delta: ' world!', first_seq: 221 },
});
process.stdout.write(JSON.stringify({ folded, text: v.composeText() }));
"""
    )
    assert out["folded"] is True
    assert out["text"].endswith("Hello world!")
    assert out["text"].count(" world!") == 1


def test_lagging_epoch_snapshot_does_not_trigger_per_turn_rewind() -> None:
    """R10-1: after an epoch switch, SSE already pushed a view to lastSeq=55
    while an older in-flight /history returns latest_seq=52 (turn last_seq=52).
    The stale snapshot must not be treated as a DB rewind/reset."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('E1');
const t1 = {
  task_id: 'T1', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'running', prompt: 'first', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:00:00Z', first_seq: 45, last_seq: 50,
};
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({ ...HIST, epoch: 'E1', latest_seq: 50, turns: [t1], events: [] });
await p0;
await settle();
const view = w.feed.turns.get('T1');
threadStore.adoptEpoch('E2');
const p1 = w.nav.reloadCurrent();
// E2 SSE replays live delta moving the view ahead of the lagging snapshot.
w.feed.applyEvent({
  seq: 55, thread_key: TK, kind: 'text_delta', task_id: 'T1',
  session_id: 'S_main', specialist: 'main', payload: { step: 1, delta: ' live' },
});
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST, epoch: 'E2', latest_seq: 52, turns: [{ ...t1, last_seq: 52 }],
  events: [{ seq: 52, thread_key: TK, kind: 'text_delta', task_id: 'T1', session_id: 'S_main', specialist: 'main', payload: { step: 1, delta: ' body' } }],
});
await p1;
await settle();
process.stdout.write(JSON.stringify({
  sameView: view === w.feed.turns.get('T1'),
  domReady: w.feed.domReady,
  lastSeq: view.lastSeq,
  text: view.composeText(),
}));
"""
    )
    assert out["sameView"] is True
    assert out["domReady"] is True
    assert out["lastSeq"] == 55
    assert out["text"] == " live"


def test_live_compaction_preserves_first_chunk_ttft() -> None:
    """R10-2: active-task live compaction keeps ttft_ms from the first chunk."""
    from nika.contracts import OutputEvent, OutputEventKind
    from nika.runtime.history_view import compact_history_events

    def _ev(seq: int, kind: OutputEventKind, payload: dict) -> OutputEvent:
        return OutputEvent(
            seq=seq, thread_key="web:t", task_id="t1", session_id="s1",
            specialist="main", kind=kind, payload=payload,
            created_at="2026-12-16T16:40:00Z",
        )

    compacted = compact_history_events(
        [
            _ev(101, "text_delta", {"step": 1, "delta": "Hel", "ttft_ms": 420, "turn_ttft_ms": 380}),
            _ev(102, "text_delta", {"step": 1, "delta": "lo"}),
        ],
        live_task_ids=frozenset({"t1"}),
    )
    deltas = [e for e in compacted if e.kind == "text_delta"]
    assert len(deltas) == 1
    assert deltas[0].payload["delta"] == "Hello"
    assert deltas[0].payload.get("ttft_ms") == 420
    assert deltas[0].payload.get("turn_ttft_ms") == 380


def test_short_chinese_overlap_dedups_on_merged_frame_continuation() -> None:
    """R10-3: history applied 'OK, looking' (seq 500) and live merged frame
    (seq 505, first_seq 498) starts with a 2-char overlap 'OK'; since
    first_seq <= appliedSeq proves continuation, overlap >= 1 must dedup."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 490, turns: [HIST.turns[1]], events: [],
});
await p0;
await settle();
w.feed.applyHistory([{ ...HIST.turns[0], status: 'running', first_seq: 495, last_seq: 500 }], [
  { seq: 500, thread_key: TK, kind: 'text_delta', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { step: 1, attempt: 1, delta: 'OK, looking', first_seq: 495 } },
], { historicalOnly: true, backfillOpen: true, latestSeq: 500 });
const before = w.feed.turns.get('task_ingress_main').composeText();
w.feed.applyEvent({
  seq: 505, thread_key: TK, kind: 'text_delta', task_id: 'task_ingress_main',
  session_id: 'sess_main_1', specialist: 'main',
  payload: { step: 1, attempt: 1, delta: 'OK, done', first_seq: 498 },
});
const u = w.feed.turns.get('task_ingress_main');
process.stdout.write(JSON.stringify({ before, text: u.composeText() }));
"""
    )
    assert out["before"] == "OK, looking"
    assert out["text"] == "OK, lookingdone"


def test_revalidate_fast_path_prunes_keeps_slid_paginated_turns() -> None:
    """R10-extra: T21..T45 loaded, earlier page T1..T20 prepended, then a tail
    revalidation returns T41..T65 through the meta.revalidate fast path
    (domReady && liveSeq < serverLatest). T21..T40 must not be pruned."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const mk = (n) => ({
  task_id: 'T' + n, session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'done', prompt: 'p' + n, sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:' + String(Math.floor(n / 2)).padStart(2, '0') + ':' + (n % 2 ? '30' : '00') + 'Z',
  updated_at: '2026-12-16T16:' + String(Math.floor(n / 2)).padStart(2, '0') + ':' + (n % 2 ? '30' : '00') + 'Z',
  first_seq: n * 10, last_seq: n * 10 + 5,
});
const tail1 = [];
for (let n = 21; n <= 45; n++) tail1.push(mk(n));
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({ ...HIST, latest_seq: 450, turns: tail1, has_more_turns: true, events: [] });
await p0;
await settle();
// loadEarlier prepends T1..T20 into both feed and the cache entry.
const origApi = w.nav.deps.api;
w.nav.deps.api = async (url, opts) => {
  if (!String(url).includes('before_turn=')) return origApi(url, opts);
  return {
    ok: true,
    json: async () => ({
      ...HIST, latest_seq: 450, has_more_turns: false,
      turns: (() => { const e = []; for (let n = 1; n <= 20; n++) e.push(mk(n)); return e; })(),
      events: [],
    }),
  };
};
await w.nav.loadEarlier('T21');
await settle();
const p1 = w.nav.reloadCurrent();
const tail2 = [];
for (let n = 41; n <= 65; n++) tail2.push(mk(n));
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST, latest_seq: 650, turns: tail2, has_more_turns: true, events: [],
});
await p1;
await settle();
process.stdout.write(JSON.stringify({
  keptT21: w.feed.turns.has('T21'),
  keptT40: w.feed.turns.has('T40'),
  keptT65: w.feed.turns.has('T65'),
}));
"""
    )
    assert out["keptT21"] is True
    assert out["keptT40"] is True
    assert out["keptT65"] is True


def test_lagging_epoch_folded_view_not_rewound() -> None:
    """R10-1b: folded T1(15)+T2(live 30) view under lagging epoch snapshot
    latest_seq=15 must not be treated as a per-turn rewind/reset."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('E1');
const t1 = {
  task_id: 'T1', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'done', prompt: 'first', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:00:00Z', first_seq: 12, last_seq: 15,
};
const t2 = {
  task_id: 'T2', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'running', prompt: '[Decision from web: approve]', sender: 'user',
  sender_specialist: '', parent_task_id: 'T1',
  created_at: '2026-12-16T16:01:00Z', first_seq: 16, last_seq: 20,
};
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({ ...HIST, epoch: 'E1', latest_seq: 15, turns: [t1, t2], events: [] });
await p0;
await settle();
const view = w.feed.turns.get('T1');
threadStore.adoptEpoch('E2');
const p1 = w.nav.reloadCurrent();
w.feed.applyEvent({
  seq: 30, thread_key: TK, kind: 'text_delta', task_id: 'T2',
  session_id: 'S_main', specialist: 'main', payload: { step: 1, delta: ' live' },
});
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST, epoch: 'E2', latest_seq: 15, turns: [t1], events: [],
});
await p1;
await settle();
process.stdout.write(JSON.stringify({
  folded: view === w.feed.turns.get('T1'),
  domReady: w.feed.domReady,
  lastSeq: view.lastSeq,
}));
"""
    )
    assert out["folded"] is True
    assert out["domReady"] is True
    assert out["lastSeq"] == 30


def test_epoch_switch_older_db_same_turn_ids_triggers_reset() -> None:
    """R11-1a: E1 had T1@80/T2@90; server swaps to an older DB (E2, latest=20,
    same task ids at 15/20). Must reset, not keep stale E1 views/text."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('E1');
const mk = (id, ls, text) => ({
  task_id: id, session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'done', prompt: 'q ' + id, sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:00:00Z', first_seq: ls - 5, last_seq: ls,
});
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, epoch: 'E1', latest_seq: 90,
  turns: [mk('T1', 80), mk('T2', 90)],
  events: [{ seq: 88, thread_key: TK, kind: 'text_delta', task_id: 'T2', session_id: 'S_main', specialist: 'main', payload: { step: 1, delta: 'old tick' } }],
});
await p0;
await settle();
const oldView = w.feed.turns.get('T2');
threadStore.adoptEpoch('E2');
const p1 = w.nav.reloadCurrent();
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST, epoch: 'E2', latest_seq: 20,
  turns: [mk('T1', 15), mk('T2', 20)],
  events: [],
});
await p1;
await settle();
const newView = w.feed.turns.get('T2');
process.stdout.write(JSON.stringify({
  replaced: newView !== oldView,
  lastSeq: newView?.lastSeq || 0,
  text: newView?.composeText() || '',
}));
"""
    )
    assert out["replaced"] is True
    assert out["lastSeq"] == 20
    assert out["text"] == ""


def test_epoch_switch_live_newer_turn_does_not_mask_regressed_turn() -> None:
    """R11-1b: during E2 reload, live SSE pushes new turn B to 70; snapshot
    (latest_seq=60) regresses turn A from view 30 to row 20 -> must reset."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('E1');
const mk = (id, ls) => ({
  task_id: id, session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'done', prompt: 'q ' + id, sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:00:00Z', first_seq: ls - 5, last_seq: ls,
});
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, epoch: 'E1', latest_seq: 30,
  turns: [mk('A', 30)],
  events: [],
});
await p0;
await settle();
const oldA = w.feed.turns.get('A');
threadStore.adoptEpoch('E2');
const p1 = w.nav.reloadCurrent();
w.feed.applyEvent({
  seq: 70, thread_key: TK, kind: 'task_started', task_id: 'B',
  session_id: 'S_main', specialist: 'main', payload: { prompt: 'q B', kind: 'ingress', status: 'running' },
});
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST, epoch: 'E2', latest_seq: 60,
  turns: [mk('A', 20), mk('B', 60)],
  events: [],
});
await p1;
await settle();
process.stdout.write(JSON.stringify({
  resetA: w.feed.turns.get('A') !== oldA,
  lastSeqA: w.feed.turns.get('A')?.lastSeq || 0,
}));
"""
    )
    assert out["resetA"] is True
    assert out["lastSeqA"] == 20


def test_tail_turn_ids_excludes_pinned_ancient_active_turn() -> None:
    """R11-2: server tail_turn_ids (select_tail_turn_ids) must exclude ancient
    pinned active turns placed ahead of the tail window."""
    from types import SimpleNamespace

    from nika.runtime.history_view import select_tail_turn_ids

    def task(tid: str, created: str, fs: int, status: str = "done") -> SimpleNamespace:
        return SimpleNamespace(
            task_id=tid, kind="ingress", status=status,
            created_at=created, first_seq=fs,
        )

    tasks = [
        task("P_OLD", "2026-12-16T10:00:00Z", 10, status="running"),
        task("T1", "2026-12-16T11:00:00Z", 20),
        task("T2", "2026-12-16T11:05:00Z", 30),
        task("T3", "2026-12-16T11:10:00Z", 40),
    ]
    ids = select_tail_turn_ids(tasks, turn_limit=2)
    assert ids == ["T2", "T3"]


def test_snapshot_window_fallback_ignores_ancient_pinned_active_row() -> None:
    """R11-2b: without explicit tailTurnIds, snapshotWindowStart must drop
    pinned active rows older than the settled tail so paginated turns survive."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const mk = (id, fs, ls, ca, st) => ({
  task_id: id, session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: st, prompt: 'p ' + id, sender: 'user', sender_specialist: '',
  created_at: ca, updated_at: ca, first_seq: fs, last_seq: ls,
});
const pOld = mk('P_OLD', 10, 15, '2026-12-16T10:00:00Z', 'need_decision');
const t2 = mk('T2', 20, 25, '2026-12-16T11:05:00Z', 'done');
const t1 = mk('T1', 16, 19, '2026-12-16T11:00:00Z', 'done');
const t3 = mk('T3', 30, 35, '2026-12-16T11:10:00Z', 'done');
w.feed.applyHistory([pOld, t1, t2], [], { latestSeq: 25, hasMoreTurns: true });
// Tail refresh returns [P_OLD, T2, T3] without tailTurnIds: T1 is older
// than T2 and must be kept (T1 < T2 window start 11:05).
w.feed.applyHistory([pOld, t2, t3], [], {
  historicalOnly: true, backfillOpen: true, latestSeq: 35, hasMoreTurns: true,
});
process.stdout.write(JSON.stringify({ keptT1: w.feed.turns.has('T1') }));
"""
    )
    assert out["keptT1"] is True


def test_one_char_overlap_does_not_strip_new_step1_content() -> None:
    """R11-3: step 1 '你好'@10 + step 2 'X'@12, then step 1 continuation
    first_seq=11 delta='好新内容'. View-level appliedSeq is 12, but step 1's
    own applied seq is 10 -> 11 > 10 so no partial overlap may be stripped."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 210,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 205 }],
  agents: [{ ...HIST.agents[0], status: 'running' }, ...HIST.agents.slice(1)],
  events: [],
});
await p0;
await settle();
const emit = (seq, payload) => w.feed.applyEvent({
  seq, thread_key: TK, kind: 'text_delta', task_id: 'task_ingress_main',
  session_id: 'sess_main_1', specialist: 'main', payload,
});
emit(220, { step: 1, attempt: 1, delta: '你好', first_seq: 220 });
emit(222, { step: 2, attempt: 1, delta: 'X', first_seq: 222 });
const before = w.feed.turns.get('task_ingress_main').composeText();
emit(226, { step: 1, attempt: 1, delta: '好新内容', first_seq: 221 });
const u = w.feed.turns.get('task_ingress_main');
process.stdout.write(JSON.stringify({ before, text: u.composeText() }));
"""
    )
    assert out["before"] == "你好\n\nX"
    assert "好新内容" in out["text"]


def test_cold_cache_revalidate_with_lagging_e2_snapshot_does_not_reset() -> None:
    """R12-1: cold open seeded with E1 cache (500) + live SSE pushes to 560;
    revalidate /history returns E2 latest_seq=520 (>= cached 500). Must not
    treat 520 < 560 as a rewind or reset the feed."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('E1');
const t1 = {
  task_id: 'T1', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'running', prompt: 'q1', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:00:00Z', first_seq: 495, last_seq: 500,
};
w.session.cache.put(TK, {
  epoch: 'E1', activity_seq: 500, latest_seq: 500, turns: [t1], events: [],
}, '"etag-e1"');
const p0 = w.nav.open(TK);
await settle();
const view = w.feed.turns.get('T1');
const es = w.sseSources.filter((s) => !s.closed).at(-1);
es.onmessage({ data: JSON.stringify({
  seq: 560, thread_key: TK, kind: 'state_sync', task_id: 'T1',
  session_id: 'S_main', specialist: 'main', payload: { state: 'notice', text: 'tick' },
}) });
if (w.pendingHist.length > 0) {
  w.pendingHist[0].resolve({ ...HIST, epoch: 'E2', latest_seq: 520, turns: [{ ...t1, last_seq: 520 }], events: [] });
}
await p0;
await settle();
process.stdout.write(JSON.stringify({
  sameView: w.feed.turns.get('T1') === view,
  domReady: w.feed.domReady,
  lastSeq: view.lastSeq,
}));
"""
    )
    assert out["sameView"] is True
    assert out["domReady"] is True
    assert out["lastSeq"] == 560


def test_tool_only_step_keeps_ttft_on_compaction() -> None:
    """R12-3: a tool-only step loses ttft_ms when a later settled-tools step
    (without ttft_ms) overwrites its state_steps entry during compaction."""
    from nika.contracts import OutputEvent, OutputEventKind
    from nika.runtime.history_view import compact_history_events

    def _ev(seq: int, kind: OutputEventKind, payload: dict) -> OutputEvent:
        return OutputEvent(
            seq=seq, thread_key="web:ttft", task_id="t_ttft", session_id="s1",
            specialist="main", kind=kind, payload=payload,
            created_at="2026-12-16T16:40:00Z",
        )

    evs = [
        _ev(10, "task_started", {"prompt": "q", "kind": "ingress", "status": "running"}),
        _ev(11, "step", {"step": 2, "channel": "tool_call", "index": 0, "tool": "bash", "status": "running"}),
        _ev(12, "step", {"step": 2, "status": "running", "tools": [{"name": "bash", "status": "running"}], "ttft_ms": 420, "turn_ttft_ms": 380}),
        _ev(13, "step", {"step": 2, "status": "done", "tools": [{"name": "bash", "status": "done"}], "context": {"k": 1}}),
    ]
    compacted = compact_history_events(evs)
    step2 = [
        e for e in compacted
        if e.kind == "step" and int(e.payload.get("step") or 0) == 2
    ]
    assert step2
    assert step2[-1].payload.get("ttft_ms") == 420
    assert step2[-1].payload.get("turn_ttft_ms") == 380


def test_idb_cold_cache_older_db_rollback_resets_feed() -> None:
    """R13-1: memory LRU empty, IDB has E1@500; server swaps to older DB
    E2@400. The IDB cold path must still reset feed (not in-place keep E1)."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('E1');
const t1 = {
  task_id: 'T1', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'running', prompt: 'q1', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:00:00Z', first_seq: 495, last_seq: 500,
};
const entry = {
  threadKey: TK, etag: '"etag-e1"', cachedAt: Date.now(),
  data: { epoch: 'E1', activity_seq: 500, latest_seq: 500, turns: [t1], events: [] },
  earlierTurns: [], earlierEvents: [], hasMoreTurns: false,
};
const cache = w.session.cache;
cache.getMemory = () => null;
cache._getIdb = () => ({});
cache.get = async () => entry;
const p0 = w.nav.open(TK);
await settle();
const oldView = w.feed.turns.get('T1');
if (w.pendingHist.length > 0) {
  w.pendingHist[0].resolve({
    ...HIST, epoch: 'E2', latest_seq: 400,
    turns: [{ ...t1, prompt: 'new db q', last_seq: 400 }], events: [],
  });
}
await p0;
await settle();
const newView = w.feed.turns.get('T1');
process.stdout.write(JSON.stringify({
  replaced: newView !== oldView,
  lastSeq: newView?.lastSeq || 0,
  prompt: newView?.promptText || '',
}));
"""
    )
    assert out["replaced"] is True
    assert out["lastSeq"] == 400


def test_memory_cache_fromcache_older_db_rollback_resets_feed() -> None:
    """R13-1b: memory cache E1@500 with global stamp bump (hasNewerLive) and
    fromCache keeping session.lastSeq low; E2@400 must still reset."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('E1');
threadStore.noteLifecycle('web:A', 210);
const t1 = {
  task_id: 'T1', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'running', prompt: 'q1', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:00:00Z', first_seq: 495, last_seq: 500,
};
w.session.cache.put(TK, {
  epoch: 'E1', activity_seq: 500, latest_seq: 500, turns: [t1], events: [],
}, '"etag-e1"');
const p0 = w.nav.open(TK);
await settle();
const oldView = w.feed.turns.get('T1');
if (w.pendingHist.length > 0) {
  w.pendingHist[0].resolve({
    ...HIST, epoch: 'E2', latest_seq: 400,
    turns: [{ ...t1, prompt: 'new db q', last_seq: 400 }], events: [],
  });
}
await p0;
await settle();
const newView = w.feed.turns.get('T1');
process.stdout.write(JSON.stringify({
  replaced: newView !== oldView,
  lastSeq: newView?.lastSeq || 0,
}));
"""
    )
    assert out["replaced"] is True
    assert out["lastSeq"] == 400


def test_tool_only_step_inherits_ttft_without_prev_state_step() -> None:
    """R13-2: tool_call delta@10 carries ttft=150; settled tools step@12 arrives
    with no prior state_step. Compaction must inherit ttft from tool_steps."""
    from nika.contracts import OutputEvent, OutputEventKind
    from nika.runtime.history_view import compact_history_events

    def _ev(seq: int, kind: OutputEventKind, payload: dict) -> OutputEvent:
        return OutputEvent(
            seq=seq, thread_key="web:t", task_id="t_tool", session_id="s1",
            specialist="main", kind=kind, payload=payload,
            created_at="2026-12-16T16:40:00Z",
        )

    evs = [
        _ev(10, "step", {"step": 2, "attempt": 1, "channel": "tool_call", "index": 0, "tool": "bash", "status": "running", "ttft_ms": 150}),
        _ev(12, "step", {"step": 2, "attempt": 1, "status": "done", "tools": [{"name": "bash", "status": "done"}]}),
    ]
    compacted = compact_history_events(evs)
    step2 = [e for e in compacted if e.kind == "step" and int(e.payload.get("step") or 0) == 2]
    assert step2
    assert max(s.payload.get("ttft_ms") or 0 for s in step2) == 150


def test_retry_attempt2_ttft_not_overwritten_by_attempt1() -> None:
    """R13-3: attempt 1 step has ttft=150/turn=400/status=retry; attempt 2 step
    carries ttft=900. Compaction must not overwrite attempt 2's 900 with 150."""
    from nika.contracts import OutputEvent, OutputEventKind
    from nika.runtime.history_view import compact_history_events

    def _ev(seq: int, kind: OutputEventKind, payload: dict) -> OutputEvent:
        return OutputEvent(
            seq=seq, thread_key="web:t", task_id="t_retry", session_id="s1",
            specialist="main", kind=kind, payload=payload,
            created_at="2026-12-16T16:40:00Z",
        )

    evs = [
        _ev(10, "step", {"step": 2, "attempt": 1, "status": "retry", "ttft_ms": 150, "turn_ttft_ms": 400}),
        _ev(12, "step", {"step": 2, "attempt": 2, "status": "running", "ttft_ms": 900}),
        _ev(14, "step", {"step": 3, "attempt": 1, "status": "running", "ttft_ms": 222}),
        _ev(16, "step", {"step": 3, "attempt": 2, "status": "running"}),
    ]
    compacted = compact_history_events(evs)
    step2 = [e for e in compacted if e.kind == "step" and int(e.payload.get("step") or 0) == 2]
    assert step2
    assert step2[-1].payload.get("attempt") == 2
    assert step2[-1].payload.get("ttft_ms") == 900
    # attempt 1's turn_ttft_ms (400) must NOT bleed into attempt 2.
    assert step2[-1].payload.get("turn_ttft_ms") != 400
    step3 = [e for e in compacted if e.kind == "step" and int(e.payload.get("step") or 0) == 3]
    assert step3
    # attempt 2 has no ttft of its own -> must NOT inherit attempt 1's 222.
    assert step3[-1].payload.get("ttft_ms") is None


def test_retry_frame_does_not_inherit_previous_attempt_tools() -> None:
    """R23-1: the retry/attempt-start frames of attempt 2 carry no tools; they
    must not inherit attempt 1's settled tool chips (wrong-owner data in the
    compacted /history step for step N attempt N+1)."""
    from nika.contracts import OutputEvent, OutputEventKind
    from nika.runtime.history_view import compact_history_events

    def _ev(seq: int, kind: OutputEventKind, payload: dict) -> OutputEvent:
        return OutputEvent(
            seq=seq, thread_key="web:t", task_id="t_tools", session_id="s1",
            specialist="main", kind=kind, payload=payload,
            created_at="2026-12-16T16:40:00Z",
        )

    settled_tools = [
        {"index": 0, "name": "bash", "status": "done", "args_summary": "ls"},
    ]
    evs = [
        _ev(10, "step", {"step": 2, "attempt": 1, "status": "running"}),
        _ev(11, "step", {"step": 2, "attempt": 1, "tools": settled_tools}),
        _ev(12, "step", {"step": 2, "status": "retry", "attempt": 2}),
        _ev(13, "step", {"step": 2, "attempt": 2, "status": "running"}),
    ]
    compacted = compact_history_events(evs)
    step2 = [
        e for e in compacted
        if e.kind == "step" and int(e.payload.get("step") or 0) == 2
    ]
    assert step2
    assert step2[-1].payload.get("attempt") == 2
    assert not step2[-1].payload.get("tools")


def test_idb_cache_plus_sse_advance_lagging_e2_snapshot_no_reset() -> None:
    """R14-1: IDB renders E1@500, SSE pushes session to 520 during net flight,
    /history returns E2@500 (>= cached 500). Baseline must be snapshotted at
    cache-render time (500), so 500 is not < 520 and feed must not reset."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('E1');
const t1 = {
  task_id: 'T1', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'running', prompt: 'q1', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:00:00Z', first_seq: 495, last_seq: 500,
};
const entry = {
  threadKey: TK, etag: '"etag-e1"', cachedAt: Date.now(),
  data: { epoch: 'E1', activity_seq: 500, latest_seq: 500, turns: [t1], events: [] },
  earlierTurns: [], earlierEvents: [], hasMoreTurns: false,
};
const cache = w.session.cache;
cache.getMemory = () => null;
cache._getIdb = () => ({});
cache.get = async () => entry;
const p0 = w.nav.open(TK);
await settle();
const view = w.feed.turns.get('T1');
const es = w.sseSources.filter((s) => !s.closed).at(-1);
es.onmessage({ data: JSON.stringify({
  seq: 520, thread_key: TK, kind: 'state_sync', task_id: 'T1',
  session_id: 'S_main', specialist: 'main', payload: { state: 'notice', text: 'tick' },
}) });
if (w.pendingHist.length > 0) {
  w.pendingHist[0].resolve({ ...HIST, epoch: 'E2', latest_seq: 500, turns: [{ ...t1, last_seq: 500 }], events: [] });
}
await p0;
await settle();
process.stdout.write(JSON.stringify({
  sameView: w.feed.turns.get('T1') === view,
  domReady: w.feed.domReady,
  lastSeq: view.lastSeq,
}));
"""
    )
    assert out["sameView"] is True
    assert out["domReady"] is True
    assert out["lastSeq"] == 520


def test_retry_step_history_replay_keeps_tools_and_ttft() -> None:
    """R14-2: retry step (attempt 2) frames carry attempt so compaction keeps
    its tools and ttft instead of collapsing into a bare running step."""
    from nika.contracts import OutputEvent, OutputEventKind
    from nika.runtime.history_view import compact_history_events

    def _ev(seq: int, kind: OutputEventKind, payload: dict) -> OutputEvent:
        return OutputEvent(
            seq=seq, thread_key="web:t", task_id="t_retry2", session_id="s1",
            specialist="main", kind=kind, payload=payload,
            created_at="2026-12-16T16:40:00Z",
        )

    evs = [
        _ev(10, "step", {"step": 2, "attempt": 1, "channel": "tool_call", "index": 0, "name": "bash", "args_summary": "ls", "ttft_ms": 150}),
        _ev(11, "step", {"step": 2, "status": "retry", "attempt": 2}),
        _ev(12, "step", {"step": 2, "attempt": 2, "status": "running", "ttft_ms": 900}),
        _ev(13, "step", {"step": 2, "attempt": 2, "tools": [{"index": 0, "name": "bash", "args_summary": "ls"}]}),
    ]
    compacted = compact_history_events(evs)
    step2 = [e for e in compacted if e.kind == "step" and int(e.payload.get("step") or 0) == 2]
    assert step2
    tools_frames = [e for e in step2 if e.payload.get("tools")]
    assert tools_frames
    assert max(e.payload.get("ttft_ms") or 0 for e in tools_frames + step2) >= 150


def test_dispatch_card_and_peer_input_line_both_indexed_in_prompt_nav() -> None:
    """R14-3: a view with both a DispatchCard and a .peer-input-line must
    index BOTH under the peer section (not either/or)."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const d1 = {
  task_id: 'D1', session_id: 'S_coder', specialist: 'coder', kind: 'dispatch',
  status: 'running', prompt: 'implement feature X', sender: 'agent', sender_specialist: 'main',
  created_at: '2026-12-16T16:39:31Z', first_seq: 25, last_seq: 30,
  dispatch: { goal: 'implement feature X', mode: 'async' },
};
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 36, turns: [d1],
  agents: [{ ...HIST.agents[0], session_id: 'S_coder', task_id: 'D1', status: 'running', specialist: 'coder' }],
  events: [],
});
await p0;
await settle();
w.agentBar.focus = 'main';
w.feed.applyFilter();
const view = w.feed.turns.get('D1');
view.addPeerLine('额外分身回调内容', { origin: '来自 main', source: { role: 'peer', senderSpecialist: 'main' }, taskId: 'D1' });
w.promptNav.sync(w.feed);
const peerTexts = w.promptNav.peerItems.map((it) => it.input.text);
process.stdout.write(JSON.stringify({ hasCard: Boolean(view.dispatchCard), peerTexts }));
"""
    )
    assert out["hasCard"] is True
    assert any("implement feature X" in t for t in out["peerTexts"])
    assert any("额外分身回调内容" in t for t in out["peerTexts"])


def test_preview_mapping_attaches_attempt_to_tool_and_tools_frames() -> None:
    """R14-2b: tool_call deltas and tools snapshots must carry attempt so
    history compaction keys them under the right attempt."""
    from nextloop import PreviewEvent, PreviewKind

    from nika.runtime.events import UnifiedPreviewBridge

    tool = UnifiedPreviewBridge._map_preview(
        PreviewEvent(
            stream_id="st", seq=1, session_id="s", turn=1, step=2, attempt=2,
            kind=PreviewKind.DELTA,
            delta={"channel": "tool_call", "index": 0, "name_delta": "bash", "arguments_delta": "{}"},
        )
    )
    assert tool is not None and tool[0] == "step"
    assert tool[1]["attempt"] == 2
    started = UnifiedPreviewBridge._map_preview(
        PreviewEvent(
            stream_id="st", seq=2, session_id="s", turn=1, step=2, attempt=2,
            kind=PreviewKind.ATTEMPT_STARTED,
        )
    )
    assert started is not None and started[1]["attempt"] == 2


def test_legacy_missing_attempt_tool_step_still_inherits_ttft() -> None:
    """R14-2c: legacy/attempt-less tool_call + state step at attempt=2 must
    still inherit ttft/tools via compatible attempt matching."""
    from nika.contracts import OutputEvent, OutputEventKind
    from nika.runtime.history_view import compact_history_events

    def _ev(seq: int, kind: OutputEventKind, payload: dict) -> OutputEvent:
        return OutputEvent(
            seq=seq, thread_key="web:t", task_id="t_legacy", session_id="s1",
            specialist="main", kind=kind, payload=payload,
            created_at="2026-12-16T16:40:00Z",
        )

    evs = [
        _ev(10, "step", {"step": 2, "channel": "tool_call", "index": 0, "name": "bash", "ttft_ms": 150}),
        _ev(12, "step", {"step": 2, "attempt": 2, "status": "running"}),
        _ev(13, "step", {"step": 2, "attempt": 2, "tools": [{"index": 0, "name": "bash", "args_summary": "ls"}]}),
    ]
    compacted = compact_history_events(evs)
    step2 = [e for e in compacted if e.kind == "step" and int(e.payload.get("step") or 0) == 2]
    assert any((e.payload.get("ttft_ms") or 0) == 150 for e in step2)


def test_title_updated_in_flight_does_not_trigger_rewound() -> None:
    """R14-extra: non-turn SSE title_updated@600 bumps session/thread seq while
    an epoch-switch /history (latest_seq=500, T1@400) is in flight. Baseline
    was snapshotted at 500 before the fetch, so 500 is not a rewind."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('E1');
const t1 = {
  task_id: 'T1', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'done', prompt: 'q1', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:00:00Z', first_seq: 395, last_seq: 400,
};
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({ ...HIST, epoch: 'E1', latest_seq: 500, turns: [t1], events: [] });
await p0;
await settle();
const view = w.feed.turns.get('T1');
threadStore.adoptEpoch('E2');
const p1 = w.nav.reloadCurrent();
const es = w.sseSources.filter((s) => !s.closed).at(-1);
es.onmessage({ data: JSON.stringify({
  seq: 600, thread_key: TK, kind: 'title_updated',
  payload: { title: 'renamed', custom_title: '' },
}) });
if (w.pendingHist.length > 0) {
  w.pendingHist[w.pendingHist.length - 1].resolve({
    ...HIST, epoch: 'E2', latest_seq: 500, turns: [{ ...t1, last_seq: 400 }], events: [],
  });
}
await p1;
await settle();
process.stdout.write(JSON.stringify({
  sameView: w.feed.turns.get('T1') === view,
  domReady: w.feed.domReady,
}));
"""
    )
    assert out["sameView"] is True
    assert out["domReady"] is True


def test_reload_current_epoch_switch_older_db_with_sse_ahead_resets() -> None:
    """R15-1: E1 snapshot 100 (T1@100) + SSE pushes T2 to 150 while
    historyMeta stays 100; server swaps to E2@120; reloadCurrent() must treat
    base as 150 (prevSessionSeq) and reset the feed."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('E1');
const t1 = {
  task_id: 'T1', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'done', prompt: 'old q', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:00:00Z', first_seq: 95, last_seq: 100,
};
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({ ...HIST, epoch: 'E1', latest_seq: 100, turns: [t1], events: [] });
await p0;
await settle();
const oldView = w.feed.turns.get('T1');
const es = w.sseSources.filter((s) => !s.closed).at(-1);
es.onmessage({ data: JSON.stringify({
  seq: 150, thread_key: TK, kind: 'text_delta', task_id: 'T2',
  session_id: 'S_main', specialist: 'main', payload: { step: 1, delta: 'old live' },
}) });
threadStore.adoptEpoch('E2');
const p1 = w.nav.reloadCurrent();
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST, epoch: 'E2', latest_seq: 120,
  turns: [{ ...t1, prompt: 'new db q', last_seq: 120 }], events: [],
});
await p1;
await settle();
const newView = w.feed.turns.get('T1');
process.stdout.write(JSON.stringify({
  replaced: newView !== oldView,
  lastSeq: newView?.lastSeq || 0,
  hasT2: w.feed.turns.has('T2'),
}));
"""
    )
    assert out["replaced"] is True
    assert out["lastSeq"] == 120
    assert out["hasT2"] is False


def test_same_epoch_rewind_below_live_cursor_triggers_full_reload() -> None:
    """R15-2: same epoch E1@500, SSE pushes live cursor to 550, then /history
    returns E1@520 (< 550 baseline) due to /rewind. Must full reload."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('E1');
const t1 = {
  task_id: 'T1', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'done', prompt: 'old q', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:00:00Z', first_seq: 495, last_seq: 500,
};
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({ ...HIST, epoch: 'E1', latest_seq: 500, turns: [t1], events: [] });
await p0;
await settle();
const oldView = w.feed.turns.get('T1');
const es = w.sseSources.filter((s) => !s.closed).at(-1);
es.onmessage({ data: JSON.stringify({
  seq: 550, thread_key: TK, kind: 'text_delta', task_id: 'T2',
  session_id: 'S_main', specialist: 'main', payload: { step: 1, delta: ' live' },
}) });
const p1 = w.nav.reloadCurrent();
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST, epoch: 'E1', latest_seq: 520,
  turns: [{ ...t1, prompt: 'rewound q', last_seq: 520 }], events: [],
});
await p1;
await settle();
const newView = w.feed.turns.get('T1');
process.stdout.write(JSON.stringify({
  replaced: newView !== oldView,
  lastSeq: newView?.lastSeq || 0,
  hasT2: w.feed.turns.has('T2'),
}));
"""
    )
    assert out["replaced"] is True
    assert out["lastSeq"] == 520
    assert out["hasT2"] is False


def test_rewind_response_triggers_reload_and_is_not_a_user_line() -> None:
    """R16-1: /rewind returns {ok, rewind:true, text}; client must not render
    it as an optimistic user line and must invalidate cache + reload history."""
    out = _run_node(
        _HARNESS
        + f"""
import {{ ComposerController }} from '{_STATIC}composer.js';
import {{ createComposerHooks }} from '{_STATIC}wiring.js';
"""
        + """
const sent = [];
const rewinds = [];
const fakeThis = {
  failedRequestIds: new Map(),
  attachmentsFor: () => [],
  setAttachments: () => {},
  renderAtts: () => {},
  hooks: {
    currentThread: () => TK,
    onSent: (...a) => sent.push(a),
    onRewind: (o) => rewinds.push(o),
    notify: () => {},
    threadRow: () => null,
  },
};
ComposerController.prototype.afterSend.call(fakeThis, {
  threadKey: TK, isCurrent: () => true, text: '/rewind 2', atts: [],
  data: { ok: true, rewind: true, text: '已回退 2 轮' },
});
// Wiring hook: invalidates cache, appends system notice, reloads current.
const calls = [];
const fakeApp = {
  session: { cache: { invalidate: (tk) => calls.push(['invalidate', tk]) } },
  nav: { curThread: TK, reloadCurrent: () => { calls.push(['reload']); return Promise.resolve(); } },
  feed: { hooks: {}, appendSystem: (t, ...rest) => calls.push(['sys', t]) },
  agentBar: { activeSessionId: () => 's1', focus: 'main' },
  composer: { specialist: 'main' },
};
const hooks = createComposerHooks(fakeApp);
hooks.onRewind({ threadKey: TK, text: '已回退 2 轮', active: true });
fakeApp.feed.hooks.onHistoryRendered?.({ prepend: false, preserveScroll: true });
await Promise.resolve();
process.stdout.write(JSON.stringify({ sent: sent.length, rewinds, calls, tk: TK }));
"""
    )
    assert out["sent"] == 0
    assert len(out["rewinds"]) == 1
    assert out["rewinds"][0]["text"] == "已回退 2 轮"
    assert ["invalidate", out["tk"]] in out["calls"]
    assert any(c[0] == "reload" for c in out["calls"])
    assert any(c[0] == "sys" for c in out["calls"])


def test_out_of_order_history_response_does_not_trigger_reset() -> None:
    """R16-2: two concurrent openHistory calls must not run; a stale older
    response arriving after a newer one must not trigger same-epoch rewind."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('E0');
const t1 = {
  task_id: 'T1', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'done', prompt: 'q1', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:00:00Z', first_seq: 495, last_seq: 500,
};
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({ ...HIST, epoch: 'E0', latest_seq: 500, turns: [t1], events: [] });
await p0;
await settle();
const p1 = w.nav.reloadCurrent();
await settle();
const before = w.pendingHist.length;
// Second concurrent openHistory on the same ctx must be ignored in flight.
void w.session.openHistory(w.session._ctx, true);
await settle();
const after = w.pendingHist.length;
const view = w.feed.turns.get('T1');
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST, epoch: 'E0', latest_seq: 560,
  turns: [{ ...t1, last_seq: 560 }], events: [],
});
await p1;
await settle();
// Stale response with older head/lower baseline arrives late.
const h = w.nav.sessionHandlers();
h.onHistory({ ...HIST, epoch: 'E0', latest_seq: 500, turns: [t1], events: [] }, { revalidate: true }, 500);
await settle();
process.stdout.write(JSON.stringify({
  before, after,
  sameView: w.feed.turns.get('T1') === view,
  domReady: w.feed.domReady,
}));
"""
    )
    assert out["before"] == out["after"]
    assert out["sameView"] is True
    assert out["domReady"] is True


def test_external_rewind_rotating_thread_epoch_drops_stale_turns() -> None:
    """R23-2: another tab / IM ran `/rewind`, which rotates `thread_epoch` but
    leaves the DB epoch alone and deletes the rewound turns. T2 then streams on
    the same page, so the snapshot head (160) is not below the request baseline
    and the seq-based rewind check cannot fire. The rotated `thread_epoch` must
    still reset the feed, otherwise the deleted turn (and its prompt / approval)
    stays on screen until a hard refresh."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const t1 = {
  task_id: 'T1', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'done', prompt: '被回退的问题', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:39:31Z', first_seq: 121, last_seq: 150,
};
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, epoch: 'ep1', thread_epoch: 'te1', latest_seq: 150,
  activity_seq: 150, turns: [t1], events: [],
});
await p0;
await settle();
const before = w.feed.turns.has('T1');
// External /rewind + new turn T2; this page's SSE accepted T2 at seq 160.
const t2 = {
  task_id: 'T2', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'running', prompt: '回退后的新问题', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:50:00Z', first_seq: 151, last_seq: 160,
};
w.session.noteSeq(160);
w.feed.applyEvent({
  seq: 160, thread_key: TK, task_id: 'T2', session_id: 'S_main',
  specialist: 'main', created_at: '2026-12-16T16:50:00Z',
  kind: 'task_started',
  payload: { kind: 'ingress', prompt: '回退后的新问题', status: 'running' },
});
await settle();
const h = w.nav.sessionHandlers();
h.onHistory({
  ...HIST, epoch: 'ep1', thread_epoch: 'te2', latest_seq: 160, activity_seq: 160,
  turns: [t2], events: [],
}, { revalidate: true }, 160);
await settle();
process.stdout.write(JSON.stringify({
  before,
  hasT1: w.feed.turns.has('T1'),
  hasT2: w.feed.turns.has('T2'),
  prompts: w.promptNav.items.map((e) => e.input.text),
  domReady: w.feed.domReady,
}));
"""
    )
    assert out["before"] is True
    assert out["hasT1"] is False
    assert out["hasT2"] is True
    assert "被回退的问题" not in out["prompts"]
    assert out["domReady"] is True


def test_rewound_reset_resubscribes_sse_to_replay_inflight_events() -> None:
    """R24-1: a revalidate that detects a server rewind must not drop events
    already delivered on the old stream after the snapshot head. Resetting the
    feed wipes them, so the session re-subscribes from the snapshot cursor and
    the server replays the gap into the fresh feed."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const t1 = {
  task_id: 'T1', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'done', prompt: '被回退的问题', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:39:31Z', first_seq: 121, last_seq: 150,
};
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, epoch: 'ep1', thread_epoch: 'te1', latest_seq: 150,
  activity_seq: 150, turns: [t1], events: [],
});
await p0;
await settle();
const firstSource = w.sseSources.filter((s) => !s.closed).at(-1);
firstSource.onopen?.();
// In-flight SSE after the external /rewind: a post-rewind message at 601 has
// already rendered on this page before the revalidate response lands.
w.session.noteSeq(601);
w.feed.applyEvent({
  seq: 601, thread_key: TK, task_id: 'T2', session_id: 'S_main',
  specialist: 'main', created_at: '2026-12-16T16:50:10Z',
  kind: 'text_delta', payload: { step: 1, delta: '回退后的新消息' },
});
await settle();
const t2 = {
  task_id: 'T2', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'running', prompt: '回退后的新问题', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:50:00Z', first_seq: 151, last_seq: 400,
};
// Drop the snapshot memory entry so the revalidation takes the full /history
// route (the SWR /history/sync shortcut is covered by the fastpath suite).
w.session.cache.clear();
const p1 = w.session.revalidate(
  w.session._ctx, new AbortController().signal, '', 601,
);
w.pendingHist[w.pendingHist.length - 1].resolve({
  ...HIST, epoch: 'ep1', thread_epoch: 'te2', latest_seq: 400,
  activity_seq: 400, turns: [t2], events: [],
});
await p1;
await settle();
const newSource = w.sseSources.filter((s) => s !== firstSource && !s.closed).at(-1);
const replayUrl = newSource ? newSource.url : '';
newSource?.onmessage?.({ data: JSON.stringify({
  seq: 601, thread_key: TK, task_id: 'T2', session_id: 'S_main',
  specialist: 'main', created_at: '2026-12-16T16:50:10Z',
  kind: 'text_delta', payload: { step: 1, delta: '回退后的新消息' },
}) });
await settle();
const view = w.feed.turns.get('T2');
process.stdout.write(JSON.stringify({
  hasT1: w.feed.turns.has('T1'),
  replayUrl,
  lastSeq: w.session.lastSeq,
  text: view ? view.composeText() : '',
}));
"""
    )
    assert out["hasT1"] is False
    assert "after_seq=400" in out["replayUrl"], out
    assert out["lastSeq"] == 601, out
    assert "回退后的新消息" in out["text"], out


def test_steer_keeps_running_turn_specialist_visible_on_focused_tab() -> None:
    """R24-2: steering a running coder turn while the coder tab is focused must
    not re-badge the turn as main — that hides it (and the steer line) from the
    feed and PromptNavigator until the server re-labels it."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const coderTurn = {
  task_id: 'TC1', session_id: 'S_coder', specialist: 'coder', kind: 'ingress',
  status: 'running', prompt: '实现新接口', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:39:31Z', first_seq: 100, last_seq: 120,
};
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 120, activity_seq: 120, turns: [coderTurn],
  agents: [{ ...HIST.agents[0], session_id: 'S_coder', task_id: 'TC1', status: 'running', specialist: 'coder' }],
  events: [],
});
await p0;
await settle();
w.agentBar.focus = 'coder';
w.feed.applyFilter();
w.feed.appendUserMessage('补充：先看这个用例', 'TC1', { isSteer: true });
await settle();
const view = w.feed.turns.get('TC1');
process.stdout.write(JSON.stringify({
  spec: view ? view.spec : '',
  visible: view ? view.root.classList.contains('hidden') === false : false,
  inputs: view ? view.userInputs.map((i) => i.text) : [],
  prompts: w.promptNav.items.map((e) => e.input.text),
}));
"""
    )
    assert out["spec"] == "coder"
    assert out["visible"] is True
    assert "补充：先看这个用例" in out["inputs"]
    assert "补充：先看这个用例" in out["prompts"]


def test_in_place_apply_history_preserves_reading_anchor() -> None:
    """R16-3: in-place applyHistory with preserveScroll while reading must
    capture/restore the scroll anchor (like reconcileHistory)."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const feedEl = w.feed.feedEl;
feedEl.clientHeight = 400;
feedEl.scrollHeight = 2000;
feedEl.scrollTop = 180;
w.feed.scroller.unpin();
let captured = 0;
let restored = 0;
w.feed.scroller.captureAnchor = () => { captured += 1; return { el: feedEl, top: 180 }; };
w.feed.scroller.restoreAnchor = () => { restored += 1; };
w.feed.applyHistory([], [], { preserveScroll: true });
process.stdout.write(JSON.stringify({ captured, restored }));
"""
    )
    assert out["captured"] == 1
    assert out["restored"] == 1


def test_sys_turn_does_not_mask_same_epoch_rewind_guard() -> None:
    """R16-4: SYS_TURN (__sys__) advanced by a notice/title event must not
    count as a dropped real turn for same-epoch rewind detection."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('E0');
const t1 = {
  task_id: 'T1', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'done', prompt: 'q1', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T16:00:00Z', first_seq: 495, last_seq: 500,
};
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({ ...HIST, epoch: 'E0', latest_seq: 500, turns: [t1], events: [] });
await p0;
await settle();
const view = w.feed.turns.get('T1');
w.feed.applyEvent({ seq: 560, kind: 'state_sync', task_id: '', payload: { state: 'notice', text: 'tick' } });
const h = w.nav.sessionHandlers();
h.onHistory({ ...HIST, epoch: 'E0', latest_seq: 520, turns: [t1], events: [] }, { revalidate: true }, 540);
await settle();
process.stdout.write(JSON.stringify({
  sameView: w.feed.turns.get('T1') === view,
  domReady: w.feed.domReady,
}));
"""
    )
    assert out["sameView"] is True
    assert out["domReady"] is True


def test_open_history_inflight_merges_retry_and_reruns() -> None:
    """R17-1: a retry timer firing while openHistory is in flight must not be
    dropped: after the in-flight request finishes, a fresh attempt runs and
    heals the stale cache instead of stalling forever."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('E1');
threadStore.adoptEpoch('E2');
w.session.cache.put(TK, {
  epoch: 'E1', activity_seq: 500, latest_seq: 500,
  turns: [{ task_id: 'T1', session_id: 'S_main', specialist: 'main', kind: 'ingress', status: 'done', prompt: 'old', first_seq: 495, last_seq: 500 }],
  events: [],
}, '"etag-e1"');
const p0 = w.nav.open(TK);
await settle();
const reqsBefore = w.pendingHist.length;
// Fire the scheduled retired-epoch revalidation while the first revalidate is
// still in flight (pendingHist has not resolved yet).
const tid = w.session.reconnectTimer;
if (tid !== null && w.timers.has(tid)) {
  const t = w.timers.get(tid);
  w.timers.delete(tid);
  t.fn();
}
await settle();
const afterTimer = w.pendingHist.length;
// In-flight request fails with 503: rerun must wait for the backoff timer
// (no immediate extra fetch), then heal once the timer fires.
if (w.pendingHist.length > 0) w.pendingHist[0].resolveRaw({ ok: false, status: 503 });
await settle();
const afterFail = w.pendingHist.length;
const tid2 = w.session.reconnectTimer;
if (tid2 !== null && w.timers.has(tid2)) {
  const t2 = w.timers.get(tid2);
  w.timers.delete(tid2);
  t2.fn();
}
await settle();
const afterBackoff = w.pendingHist.length;
if (w.pendingHist.length > 0) {
  w.pendingHist[w.pendingHist.length - 1].resolve({
    ...HIST, epoch: 'E2', latest_seq: 600,
    turns: [{ task_id: 'T1', session_id: 'S_main', specialist: 'main', kind: 'ingress', status: 'done', prompt: 'fresh', first_seq: 595, last_seq: 600 }],
    events: [],
  });
}
await p0;
await settle();
process.stdout.write(JSON.stringify({
  reqsBefore, afterTimer, afterFail, afterBackoff,
  feedEpoch: w.feed.historyMeta?.epoch || '',
  prompt: w.feed.turns.get('T1')?.promptText || '',
}));
"""
    )
    assert out["afterFail"] == out["reqsBefore"]
    assert out["afterBackoff"] > out["reqsBefore"]
    assert out["feedEpoch"] == "E2"
    assert out["prompt"] == "fresh"


def test_rewind_receipt_targets_thread_and_flushes_once_after_reload() -> None:
    """R17-2/R19-2: rewind invalidates cache, reloads, and flushes its receipt
    once after reload settles when still on the target thread."""
    out = _run_node(
        _HARNESS
        + f"""
import {{ createComposerHooks }} from '{_STATIC}wiring.js';
const sys = [];
const invalidated = [];
let reloads = 0;
let stale = false;
let renderedCb = null;
const fakeApp = {{
  session: {{
    generation: 2,
    isHistoryStale: () => stale,
    cache: {{ invalidate: (tk) => invalidated.push(tk) }},
  }},
  nav: {{
    curThread: TK,
    reloadCurrent: () => {{ reloads += 1; return Promise.resolve(); }},
  }},
  feed: {{
    hooks: {{ set onHistoryRendered(fn) {{ renderedCb = fn; }}, get onHistoryRendered() {{ return renderedCb; }} }},
    appendSystem: (t) => sys.push(t),
  }},
  agentBar: {{ activeSessionId: () => 's1', focus: 'main' }},
  composer: {{ specialist: 'main' }},
}};
const hooks = createComposerHooks(fakeApp);
// Stale session: reload promise settling must not flush prematurely.
stale = true;
hooks.onRewind({{ threadKey: TK, text: '已回退 2 轮', active: true }});
await Promise.resolve();
const sysBeforeHealthy = sys.length;
// Non-prepend render after healing flushes exactly once.
fakeApp.feed.hooks.onHistoryRendered({{ prepend: true, preserveScroll: true }});
const sysAfterPrepend = sys.length;
stale = false;
fakeApp.feed.hooks.onHistoryRendered({{ prepend: false, preserveScroll: true }});
fakeApp.feed.hooks.onHistoryRendered({{ prepend: false, preserveScroll: true }});
process.stdout.write(JSON.stringify({{
  invalidated, reloads, sysBeforeHealthy, sysAfterPrepend, sys, tk: TK,
}}));
"""
    )
    assert out["invalidated"] == [out["tk"]]
    assert out["reloads"] == 1
    assert out["sysBeforeHealthy"] == 0
    assert out["sysAfterPrepend"] == 0
    assert out["sys"] == ["已回退 2 轮"]


def test_rewind_receipt_flushes_on_in_place_refresh_and_queues_multiple() -> None:
    """R18-1/R19-2: /rewind on in-place refresh (preserveScroll=true, no
    rewind, prepend=false) must flush; consecutive rewinds queue not overwrite."""
    out = _run_node(
        _HARNESS
        + f"""
import {{ createComposerHooks }} from '{_STATIC}wiring.js';
const sys = [];
let renderedCb = null;
let stale = true;
const fakeApp = {{
  session: {{
    generation: 2,
    isHistoryStale: () => stale,
    cache: {{ invalidate: () => {{}} }},
  }},
  nav: {{ curThread: TK, reloadCurrent: () => Promise.resolve() }},
  feed: {{
    hooks: {{ set onHistoryRendered(fn) {{ renderedCb = fn; }}, get onHistoryRendered() {{ return renderedCb; }} }},
    appendSystem: (t) => sys.push(t),
  }},
  agentBar: {{ activeSessionId: () => 's1', focus: 'main' }},
  composer: {{ specialist: 'main' }},
}};
const hooks = createComposerHooks(fakeApp);
hooks.onRewind({{ threadKey: TK, text: '第一条回执', active: true }});
hooks.onRewind({{ threadKey: TK, text: '第二条回执', active: true }});
await Promise.resolve();
// loadEarlier prepend must not flush.
fakeApp.feed.hooks.onHistoryRendered({{ prepend: true, preserveScroll: true }});
const afterPrepend = sys.length;
// In-place refresh: preserveScroll=true but prepend=false -> flush queue.
fakeApp.feed.hooks.onHistoryRendered({{ prepend: false, preserveScroll: true }});
process.stdout.write(JSON.stringify({{ afterPrepend, sys }}));
"""
    )
    assert out["afterPrepend"] == 0
    assert out["sys"] == ["第一条回执", "第二条回执"]


def test_load_earlier_while_pinned_unpins_and_keeps_anchor() -> None:
    """R17-3: clicking loadEarlier while PINNED must unpin and keep the anchor
    so the newly prepended older page is not yanked back to bottom."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
await openClean(w);
const feedEl = w.feed.feedEl;
feedEl.clientHeight = 400;
feedEl.scrollHeight = 2000;
feedEl.scrollTop = 1600;
w.feed.scroller.pinned = true;
const origApi = w.nav.deps.api;
w.nav.deps.api = async (url, opts) => {
  if (!String(url).includes('before_turn=')) return origApi(url, opts);
  return {
    ok: true,
    json: async () => {
      feedEl.scrollHeight += 600;
      return {
        ...HIST,
        turns: [{ ...HIST.turns[0], task_id: 'older_page', prompt: '更早消息', created_at: '2026-12-16T15:00:00Z', first_seq: 2, last_seq: 3 }],
        events: [], has_more_turns: false,
      };
    },
  };
};
const origApply = w.feed.applyHistory.bind(w.feed);
w.feed.applyHistory = (...args) => {
  feedEl.scrollHeight += 600;
  return origApply(...args);
};
await w.nav.loadEarlier(HIST.turns[0].task_id);
await settle();
process.stdout.write(JSON.stringify({
  pinned: w.feed.scroller.pinned,
  scrollTop: feedEl.scrollTop,
  hasOlder: w.feed.turns.has('older_page'),
}));
"""
    )
    assert out["hasOlder"] is True
    assert out["pinned"] is False
    assert out["scrollTop"] == 2200





def test_rewind_receipt_not_flushed_when_reload_only_schedules_retry() -> None:
    """R20-1: first reload returns 5xx (only schedules retry, no render); the
    receipt must wait for the retry's successful render instead of being
    appended to the old feed and wiped by rewind reset."""
    out = _run_node(
        _HARNESS
        + f"""
import {{ createComposerHooks }} from '{_STATIC}wiring.js';
const sys = [];
let stale = false;
let renderedCb = null;
const fakeApp = {{
  session: {{
    generation: 2,
    isHistoryStale: () => stale,
    cache: {{ invalidate: () => {{}} }},
  }},
  nav: {{ curThread: TK, reloadCurrent: () => Promise.resolve() }},
  feed: {{
    hooks: {{ set onHistoryRendered(fn) {{ renderedCb = fn; }}, get onHistoryRendered() {{ return renderedCb; }} }},
    appendSystem: (t) => sys.push(t),
  }},
  agentBar: {{ activeSessionId: () => 's1', focus: 'main' }},
  composer: {{ specialist: 'main' }},
}};
const hooks = createComposerHooks(fakeApp);
hooks.onRewind({{ threadKey: TK, text: '已回退 2 轮', active: true }});
await Promise.resolve();
await Promise.resolve();
const afterReloadSettled = sys.length;
// Retry succeeds -> rewound cold render triggers non-prepend render.
fakeApp.feed.hooks.onHistoryRendered({{ prepend: false, preserveScroll: false }});
process.stdout.write(JSON.stringify({{ afterReloadSettled, sys }}));
"""
    )
    assert out["afterReloadSettled"] == 0
    assert out["sys"] == ["已回退 2 轮"]


def test_stale_retry_exhaustion_does_not_report_offline_while_sse_live() -> None:
    """R20-2: exhausting retired-epoch revalidation while SSE stays open must
    not flip conn state to offline."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('ep1');
threadStore.adoptEpoch('ep2');
const p0 = w.nav.open(TK);
let served = 0;
const serve = async (ep) => {
  while (served < w.pendingHist.length) {
    w.pendingHist[served].resolve({ ...HIST, epoch: ep, latest_seq: 250 });
    served += 1;
    await settle();
  }
};
await serve('ep1');
// Simulate the SSE stream having opened (live) before retries exhaust.
w.sseSources.filter((s) => !s.closed).at(-1).onopen?.();
await settle();
for (let i = 0; i < 10 && w.session.reconnectTimer !== null; i++) {
  const id = w.session.reconnectTimer;
  const t = w.timers.get(id);
  w.timers.delete(id);
  t.fn();
  await settle();
  await serve('ep1');
  w.sseSources.filter((s) => !s.closed).at(-1)?.onopen?.();
}
const sseLive = w.sseSources.some((s) => !s.closed);
process.stdout.write(JSON.stringify({
  sseLive,
  conn: w.feed.connStatus,
  retryFailures: w.session.retryFailures,
}));
"""
    )
    assert out["sseLive"] is True
    assert out["conn"] != "offline"
    assert out["retryFailures"] > 5


def test_cancel_cache_catch_up_releases_hold_and_keeps_pill_visible() -> None:
    """R20-3a: cancelling cache catch-up hold must exit the hold state so the
    new-message pill and follow logic work again."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const feedEl = w.feed.feedEl;
feedEl.clientHeight = 400;
feedEl.scrollHeight = 2000;
feedEl.scrollTop = 1600;
w.feed.scroller.pinned = true;
w.feed.beginCacheCatchUp();
const during = { mode: w.feed.scroller.state.mode, pill: w.feed.scroller.state.pillVisible };
w.feed.cancelCacheCatchUp();
const after = { mode: w.feed.scroller.state.mode, pill: w.feed.scroller.state.pillVisible };
process.stdout.write(JSON.stringify({ during, after }));
"""
    )
    assert out["during"] == {"mode": "READING", "pill": False}
    assert out["after"]["pill"] is True


def test_same_millisecond_optimistic_messages_use_distinct_keys() -> None:
    """R20-3b: two optimistic messages in the same millisecond must get unique
    pending keys instead of colliding on Date.now()."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
await openClean(w);
const origNow = Date.now;
Date.now = () => 1700000000000;
w.feed.appendUserMessage('第一条', '', {});
w.feed.appendUserMessage('第二条', '', {});
Date.now = origNow;
const keys = [...w.feed.turns.keys()].filter((k) => k.startsWith('pending:'));
process.stdout.write(JSON.stringify({ count: keys.length, keys }));
"""
    )
    assert out["count"] == 2


def test_finish_cache_catch_up_respects_user_upward_gesture() -> None:
    """R21-1: while catch-up hold is active, a user wheel-up sets lastGesture
    UP; finishCacheCatchUp must not scroll back to bottom or hide the pill."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const feedEl = w.feed.feedEl;
feedEl.clientHeight = 400;
feedEl.scrollHeight = 2000;
feedEl.scrollTop = 1600;
w.feed.scroller.pinned = true;
w.feed.beginCacheCatchUp();
const during = w.feed.scroller.state.mode;
// User wheels up and scrolls into reading position.
w.feed.scroller.applyAction({ type: 'wheel-up', canScrollUp: true });
feedEl.scrollTop = 1000;
let scrolledBottom = 0;
const orig = w.feed.scroller.scrollToBottom.bind(w.feed.scroller);
w.feed.scroller.scrollToBottom = (...a) => { scrolledBottom += 1; return orig(...a); };
w.feed.finishCacheCatchUp();
process.stdout.write(JSON.stringify({
  during,
  scrolledBottom,
  pinned: w.feed.scroller.pinned,
  mode: w.feed.scroller.state.mode,
  pill: w.feed.scroller.state.pillVisible,
  scrollTop: feedEl.scrollTop,
}));
"""
    )
    assert out["during"] == "READING"
    assert out["scrolledBottom"] == 0
    assert out["pinned"] is False
    assert out["mode"] == "READING"
    assert out["pill"] is True
    assert out["scrollTop"] == 1000


def test_missing_history_render_does_not_flush_rewind_receipt() -> None:
    """R21-2: a synthesized missing:true render must not consume the queued
    /rewind receipt; only a real completed render flushes it."""
    out = _run_node(
        _HARNESS
        + f"""
import {{ createComposerHooks }} from '{_STATIC}wiring.js';
const sys = [];
let renderedCb = null;
const fakeApp = {{
  session: {{
    generation: 2,
    isHistoryStale: () => false,
    cache: {{ invalidate: () => {{}} }},
  }},
  nav: {{ curThread: TK, reloadCurrent: () => Promise.resolve() }},
  feed: {{
    hooks: {{ set onHistoryRendered(fn) {{ renderedCb = fn; }}, get onHistoryRendered() {{ return renderedCb; }} }},
    appendSystem: (t) => sys.push(t),
  }},
  agentBar: {{ activeSessionId: () => 's1', focus: 'main' }},
  composer: {{ specialist: 'main' }},
}};
const hooks = createComposerHooks(fakeApp);
hooks.onRewind({{ threadKey: TK, text: '已回退', active: true }});
fakeApp.feed.hooks.onHistoryRendered({{ prepend: false, preserveScroll: true, missing: true }});
const afterMissing = sys.length;
fakeApp.feed.hooks.onHistoryRendered({{ prepend: false, preserveScroll: true }});
process.stdout.write(JSON.stringify({{ afterMissing, sys }}));
"""
    )
    assert out["afterMissing"] == 0
    assert out["sys"] == ["已回退"]


def test_reconcile_history_hydrates_prompt_for_existing_shell_view() -> None:
    """R21-3: existing shell view with no userInputs must get its prompt
    hydrated from a reconcileHistory snapshot even when its lastSeq is ahead."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({ ...HIST, latest_seq: 140, turns: [HIST.turns[1]], events: [] });
await p0;
await settle();
w.feed.applyEvent({
  seq: 150, thread_key: TK, kind: 'task_started', task_id: 'T_SHELL',
  session_id: 'sess_shell', specialist: 'main', created_at: '2026-12-16T16:45:00Z',
  payload: { kind: 'ingress', status: 'running', prompt: '' },
});
w.feed.applyEvent({
  seq: 152, thread_key: TK, kind: 'text_delta', task_id: 'T_SHELL',
  session_id: 'sess_shell', specialist: 'main',
  payload: { step: 1, delta: 'partial' },
});
w.feed.reconcileHistory({
  latest_seq: 160,
  turns: [{
    task_id: 'T_SHELL', session_id: 'sess_shell', specialist: 'main', kind: 'ingress',
    status: 'running', prompt: '用户真正的问题', sender: 'user', sender_specialist: '',
    created_at: '2026-12-16T16:45:00Z', first_seq: 149, last_seq: 152,
  }],
  events: [], has_more_turns: false,
}, {});
const v = w.feed.turns.get('T_SHELL');
process.stdout.write(JSON.stringify({
  prompts: v.userInputs.filter((i) => !i.isSteer).map((i) => i.text),
  text: v.composeText(),
}));
"""
    )
    assert out["prompts"] == ["用户真正的问题"]
    assert out["text"] == "partial"


def test_reconcile_history_does_not_regress_terminal_or_decided_dispatch_card() -> None:
    """R22-1: existing dispatch card finished/decided must not be refreshed back
    to need_decision from a stale reconcileHistory snapshot row."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const mkDispatch = (status, lastSeq) => ({
  task_id: 'D1', session_id: 'S_coder', specialist: 'coder', kind: 'dispatch',
  status, prompt: 'dispatch goal text', sender: 'agent', sender_specialist: 'main',
  created_at: '2026-12-16T16:39:31Z', first_seq: 100, last_seq: lastSeq,
  dispatch: { goal: 'dispatch goal text', mode: 'async' },
});
w.feed.applyHistory([mkDispatch('need_decision', 150)], [], { latestSeq: 160 });
await settle();
const v = w.feed.turns.get('D1');
w.feed.applyEvent({
  seq: 200, thread_key: TK, kind: 'final', task_id: 'D1', session_id: 'S_coder',
  specialist: 'coder', payload: { text: 'dispatch done' },
});
await settle();
const statusAfterFinal = v.dispatchCard?.state?.status;
w.feed.reconcileHistory({
  latest_seq: 210, turns: [mkDispatch('need_decision', 150)], events: [], has_more_turns: false,
}, {});
const statusAfterStaleReconcile = v.dispatchCard?.state?.status;
process.stdout.write(JSON.stringify({
  statusAfterFinal, statusAfterStaleReconcile,
  promptLines: v.userInputs.length,
}));
"""
    )
    assert out["statusAfterFinal"] == "done"
    assert out["statusAfterStaleReconcile"] == "done"
    assert out["promptLines"] == 0


def test_cancel_cache_catch_up_preserves_dragging_mode() -> None:
    """R22-2: releasing catch-up hold during an active drag must keep DRAGGING
    and never pin/scroll to bottom."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const feedEl = w.feed.feedEl;
feedEl.clientHeight = 400;
feedEl.scrollHeight = 2000;
feedEl.scrollTop = 1600;
w.feed.scroller.pinned = true;
w.feed.beginCacheCatchUp();
w.feed.scroller.applyAction({ type: 'drag-start' });
feedEl.scrollTop = 900;
let scrolledBottom = 0;
const orig = w.feed.scroller.scrollToBottom.bind(w.feed.scroller);
w.feed.scroller.scrollToBottom = (...a) => { scrolledBottom += 1; return orig(...a); };
w.feed.finishCacheCatchUp();
process.stdout.write(JSON.stringify({
  mode: w.feed.scroller.state.mode,
  pill: w.feed.scroller.state.pillVisible,
  scrolledBottom,
  scrollTop: feedEl.scrollTop,
}));
"""
    )
    assert out["mode"] == "DRAGGING"
    assert out["pill"] is True
    assert out["scrolledBottom"] == 0
    assert out["scrollTop"] == 900


def test_replayed_steer_echo_does_not_poison_steer_balance_for_future_steer() -> None:
    """R22-3: replaying state_sync steered without a local optimistic line must
    not drive steerBalance negative and swallow a later real steer of the same
    text."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
await openClean(w);
const v = w.feed.turns.get('task_ingress_main');
w.feed.reconcileHistory({
  latest_seq: 300,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 300 }],
  events: [
    { seq: 300, thread_key: TK, kind: 'state_sync', task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main', payload: { state: 'steered', text: '继续' } },
  ],
  has_more_turns: false,
}, {});
const afterReplay = v.userInputs.filter((i) => i.isSteer && i.text === '继续').length;
const balanceAfterReplay = v.steerBalance?.get('继续') || 0;
w.feed.appendUserMessage('继续', 'task_ingress_main', { isSteer: true, specialist: 'main' });
const afterUserSteer = v.userInputs.filter((i) => i.isSteer && i.text === '继续').length;
process.stdout.write(JSON.stringify({ afterReplay, balanceAfterReplay, afterUserSteer }));
"""
    )
    assert out["afterReplay"] == 1
    assert out["balanceAfterReplay"] == 0
    assert out["afterUserSteer"] == 2


def test_live_steer_echo_does_not_poison_steer_balance_for_future_steer() -> None:
    """R25-1: a live (non-replay) steer echo from another tab / IM has no local
    optimistic line to claim. It must render without decrementing steerBalance,
    otherwise the next local steer with the same text is swallowed and never
    reaches the feed or PromptNavigator."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const running = { ...HIST.turns[0], status: 'running', last_seq: 120 };
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 120, activity_seq: 120, turns: [running], events: [],
});
await p0;
await settle();
const v = w.feed.turns.get('task_ingress_main');
w.feed.applyEvent({
  seq: 300, thread_key: TK, kind: 'state_sync',
  task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main',
  created_at: '2026-12-16T16:45:00Z',
  payload: {
    state: 'steered', text: '继续',
    origin_event_id: 'web:' + TK + ':other-tab-request',
  },
});
await settle();
const afterEcho = v.userInputs.filter((i) => i.isSteer && i.text === '继续').length;
const balanceAfterEcho = v.steerBalance?.get('继续') || 0;
w.feed.appendUserMessage('继续', 'task_ingress_main', { isSteer: true });
await settle();
const afterLocal = v.userInputs.filter((i) => i.isSteer && i.text === '继续').length;
process.stdout.write(JSON.stringify({
  afterEcho,
  balanceAfterEcho,
  afterLocal,
  prompts: w.promptNav.items.map((e) => e.input.text),
}));
"""
    )
    assert out["afterEcho"] == 1
    assert out["balanceAfterEcho"] == 0, out
    assert out["afterLocal"] == 2, out
    assert out["prompts"].count("继续") == 2, out


def test_replayed_own_steer_echo_shadows_the_local_line_once() -> None:
    """R26-1: our own echo can be replayed by /history before the POST response
    appends the optimistic line. It must leave the same -1 shadow a live early
    echo does, so the local line is claimed (no duplicate bubble, no leftover
    +1 balance that no later frame would ever consume)."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const running = { ...HIST.turns[0], status: 'running', last_seq: 120 };
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 120, activity_seq: 120, turns: [running], events: [],
});
await p0;
await settle();
const v = w.feed.turns.get('task_ingress_main');
w.feed.noteLocalSend('req-early');
w.feed.reconcileHistory({
  latest_seq: 300,
  turns: [{ ...running, last_seq: 300 }],
  events: [{
    seq: 300, thread_key: TK, kind: 'state_sync',
    task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main',
    payload: {
      state: 'steered', text: '补充一下',
      origin_event_id: 'web:' + TK + ':req-early',
    },
  }],
  has_more_turns: false,
}, {});
const afterReplay = v.userInputs.filter(
  (i) => i.isSteer && i.text === '补充一下',
).length;
const balanceAfterReplay = v.steerBalance?.get('补充一下') || 0;
w.feed.appendUserMessage('补充一下', 'task_ingress_main', { isSteer: true });
const afterLocal = v.userInputs.filter(
  (i) => i.isSteer && i.text === '补充一下',
).length;
process.stdout.write(JSON.stringify({
  afterReplay,
  balanceAfterReplay,
  afterLocal,
  balanceAfterLocal: v.steerBalance?.get('补充一下') || 0,
}));
"""
    )
    assert out["afterReplay"] == 1
    assert out["balanceAfterReplay"] < 0, out
    assert out["afterLocal"] == 1, out
    assert out["balanceAfterLocal"] == 0, out


def test_failed_steer_post_undoes_the_echo_shadow() -> None:
    """R26-2: our echo lands while the POST is in flight (shadow -1), then the
    POST fails. The shadow must be undone, otherwise a later local steer with
    the same text is silently swallowed."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const running = { ...HIST.turns[0], status: 'running', last_seq: 120 };
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 120, activity_seq: 120, turns: [running], events: [],
});
await p0;
await settle();
const v = w.feed.turns.get('task_ingress_main');
w.feed.noteLocalSend('req-timeout');
w.feed.applyEvent({
  seq: 310, thread_key: TK, kind: 'state_sync',
  task_id: 'task_ingress_main', session_id: 'sess_main_1', specialist: 'main',
  created_at: '2026-12-16T16:45:00Z',
  payload: {
    state: 'steered', text: '继续',
    origin_event_id: 'web:' + TK + ':req-timeout',
  },
});
await settle();
const balanceAfterEcho = v.steerBalance?.get('继续') || 0;
w.feed.clearLocalSend('req-timeout');
const balanceAfterFail = v.steerBalance?.get('继续') || 0;
w.feed.appendUserMessage('继续', 'task_ingress_main', { isSteer: true });
await settle();
process.stdout.write(JSON.stringify({
  balanceAfterEcho,
  balanceAfterFail,
  lines: v.userInputs.filter((i) => i.isSteer && i.text === '继续').length,
}));
"""
    )
    assert out["balanceAfterEcho"] < 0, out
    assert out["balanceAfterFail"] == 0, out
    assert out["lines"] == 2, out


def test_reconcile_history_does_not_claim_unapplied_taskless_event_seq() -> None:
    """R26-3: reconcile skips task-less events (thread-level state_sync). Their
    seq must stay outside the applied ceiling, so the session cursor is not
    advanced past a system line that was never rendered."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const running = { ...HIST.turns[0], status: 'running', last_seq: 120 };
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 120, activity_seq: 120, turns: [running], events: [],
});
await p0;
await settle();
const applied = w.feed.reconcileHistory({
  latest_seq: 133,
  turns: [{ ...running, last_seq: 132 }],
  events: [
    {
      seq: 132, thread_key: TK, kind: 'state_sync',
      task_id: 'task_ingress_main', session_id: 'sess_main_1',
      specialist: 'main', payload: { state: 'running' },
    },
    {
      seq: 133, thread_key: TK, kind: 'state_sync',
      task_id: '', session_id: '', specialist: 'main',
      payload: { state: 'stopped' },
    },
  ],
  has_more_turns: false,
}, {});
process.stdout.write(JSON.stringify({ applied }));
"""
    )
    assert out["applied"] == 132, out


def test_lagging_snapshot_row_still_hydrates_a_missing_prompt() -> None:
    """R27-3: a live view can run ahead of a lagging /history row. The
    watermark guard must keep lifecycle state from regressing, but the prompt
    itself is immutable — it still has to hydrate, otherwise the user's own
    input never appears and every refresh re-runs a full backfill."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const running = {
  ...HIST.turns[0], status: 'running', prompt: '', last_seq: 100,
};
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 100, activity_seq: 100, turns: [running], events: [],
});
await p0;
await settle();
const v = w.feed.turns.get('task_ingress_main');
const inputsBefore = v.userInputs.length;
// Live SSE pushes the view ahead of the snapshot row.
w.feed.applyEvent({
  seq: 120, thread_key: TK, kind: 'text_delta',
  task_id: 'task_ingress_main', session_id: 'sess_main_1',
  specialist: 'main', created_at: '2026-12-16T16:45:00Z',
  payload: { step: 1, delta: '实时输出' },
});
await settle();
// The live view watermark is ahead of the snapshot row.
v.lastSeq = 120;
// Lagging backfill row carries the prompt but an older last_seq.
w.feed.reconcileHistory({
  latest_seq: 120,
  turns: [{ ...HIST.turns[0], status: 'running', last_seq: 100 }],
  events: [],
  has_more_turns: false,
}, {});
await settle();
process.stdout.write(JSON.stringify({
  inputsBefore,
  inputs: v.userInputs.length,
  prompts: w.promptNav.items.map((e) => e.input.text),
}));
"""
    )
    assert out["inputsBefore"] == 0, out
    assert out["inputs"] == 1, out
    assert "我想提高一下我们 compact 现在的能力" in out["prompts"], out


def test_compacted_delta_ttft_survives_without_step_frame() -> None:
    """R27-4: a compacted delta can carry ttft_ms while the matching `step`
    frame is outside the window. The first-token latency must not be dropped."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const running = { ...HIST.turns[0], status: 'running', last_seq: 130 };
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 130, activity_seq: 130, turns: [running],
  events: [{
    seq: 121, thread_key: TK, kind: 'text_delta',
    task_id: 'task_ingress_main', session_id: 'sess_main_1',
    specialist: 'main', created_at: '2026-12-16T16:45:00Z',
    payload: { step: 1, delta: '首字输出', ttft_ms: 420 },
  }],
});
await p0;
await settle();
const v = w.feed.turns.get('task_ingress_main');
process.stdout.write(JSON.stringify({
  ttft: v.steps.firstTtft(),
  text: v.composeText(),
}));
"""
    )
    assert out["text"] == "首字输出", out
    assert out["ttft"] == 420, out


def test_pending_delta_ttft_does_not_leak_into_a_retry_row() -> None:
    """R28-1a: a compacted delta's ttft for step N must not pre-fill a later
    retry of the same step: the retry starts its own clock and its own ttft_ms
    has to win, with the waiting indicator intact until then."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const running = { ...HIST.turns[0], status: 'running', last_seq: 130 };
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 130, activity_seq: 130, turns: [running],
  events: [{
    seq: 121, thread_key: TK, kind: 'text_delta',
    task_id: 'task_ingress_main', session_id: 'sess_main_1',
    specialist: 'main', created_at: '2026-12-16T16:45:00Z',
    payload: { step: 5, delta: '首字输出', ttft_ms: 420, attempt: 1 },
  }],
});
await p0;
await settle();
// The step 5 retry opens the row for the first time on this page, then
// reports its own first-token latency.
w.feed.applyEvent({
  seq: 260, thread_key: TK, kind: 'step',
  task_id: 'task_ingress_main', session_id: 'sess_main_1',
  specialist: 'main', created_at: '2026-12-16T16:46:00Z',
  payload: { step: 5, attempt: 2, status: 'running' },
});
await settle();
const v = w.feed.turns.get('task_ingress_main');
const beforeOwn = v.steps.byNum.get(5)?.ttftMs ?? null;
w.feed.applyEvent({
  seq: 262, thread_key: TK, kind: 'step',
  task_id: 'task_ingress_main', session_id: 'sess_main_1',
  specialist: 'main', created_at: '2026-12-16T16:46:05Z',
  payload: { step: 5, attempt: 2, status: 'running', ttft_ms: 900 },
});
await settle();
process.stdout.write(JSON.stringify({
  beforeOwn,
  ttft: v.steps.byNum.get(5)?.ttftMs ?? null,
}));
"""
    )
    assert out["beforeOwn"] is None, out
    assert out["ttft"] == 900, out


def test_pending_delta_ttft_cleared_on_resume() -> None:
    """R28-1b: a resume resets the step rows; a pending latency from before the
    resume must not surface on the new run's rows or summary."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const running = { ...HIST.turns[0], status: 'running', last_seq: 130 };
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 130, activity_seq: 130, turns: [running],
  events: [{
    seq: 121, thread_key: TK, kind: 'text_delta',
    task_id: 'task_ingress_main', session_id: 'sess_main_1',
    specialist: 'main', created_at: '2026-12-16T16:45:00Z',
    payload: { step: 3, delta: '旧的输出', ttft_ms: 420, attempt: 1 },
  }],
});
await p0;
await settle();
const v = w.feed.turns.get('task_ingress_main');
v.steps.sealSegment?.();
v.steps.awaitingResume = true;
w.feed.applyEvent({
  seq: 260, thread_key: TK, kind: 'step',
  task_id: 'task_ingress_main', session_id: 'sess_main_1',
  specialist: 'main', created_at: '2026-12-16T16:50:00Z',
  payload: { step: 3, attempt: 1, status: 'running' },
});
await settle();
const row = v.steps.byNum.get(3);
process.stdout.write(JSON.stringify({
  pending: v.steps.pendingTtft.size,
  ttft: row?.ttftMs ?? null,
}));
"""
    )
    assert out["pending"] == 0, out
    assert out["ttft"] is None, out


def test_steer_shadow_registry_stays_bounded() -> None:
    """R27-2: the per-request echo shadow registry must not grow without bound
    on a long-lived page (pending requests and own-request ids are capped)."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
const running = { ...HIST.turns[0], status: 'running', last_seq: 120 };
const p0 = w.nav.open(TK);
w.pendingHist[0].resolve({
  ...HIST, latest_seq: 120, activity_seq: 120, turns: [running], events: [],
});
await p0;
await settle();
for (let i = 0; i < 40; i += 1) {
  w.feed.noteLocalSend('req-' + i);
  w.feed.applyEvent({
    seq: 300 + i, thread_key: TK, kind: 'state_sync',
    task_id: 'task_ingress_main', session_id: 'sess_main_1',
    specialist: 'main', created_at: '2026-12-16T16:45:00Z',
    payload: {
      state: 'steered', text: 'line ' + i,
      origin_event_id: 'web:' + TK + ':req-' + i,
    },
  });
  await settle();
}
process.stdout.write(JSON.stringify({
  shadows: w.feed.steerShadows.size,
  pending: w.feed.pendingLocalSends.size,
  own: w.feed.ownSteerReqs.size,
}));
"""
    )
    assert out["shadows"] <= 16, out
    assert out["pending"] <= 16, out
    assert out["own"] <= 16, out


def test_dispatch_and_peer_turns_do_not_force_full_backfill() -> None:
    """R28-3: dispatch prompts live on the DispatchCard and peer prompts on
    `.peer-input-line`; neither is a missing user input, so a background
    revalidate must still take the metadata-only fast path (while a snapshot
    event whose effect is not on screen must still force the full path)."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
await openClean(w);
const feed = w.feed;
const views = [...new Set(feed.turns.values())];
const report = views.map((v) => {
  const row = HIST.turns.find((t) => t.task_id === v.key) || {};
  return {
    key: v.key,
    dispatch: Boolean(v.dispatchCard),
    missing: feed.hasMissingSnapshotPrompt(row),
  };
});
const pendingEvents = feed.snapshotEventsUnapplied([
  { seq: 900, thread_key: TK, task_id: 'task_disp_tt', kind: 'need_decision',
    payload: { approval_id: 'AP9', text: 'second?' } },
]);
process.stdout.write(JSON.stringify({ report, pendingEvents }));
"""
    )
    dispatch = [r for r in out["report"] if r["dispatch"]]
    assert dispatch, out
    assert all(r["missing"] is False for r in dispatch), out
    assert out["pendingEvents"] is True, out


def test_folded_decision_prompt_hydrates_on_dispatch_card_view() -> None:
    """R29-1: a remote decision sub-task is folded into its parent dispatch
    TurnView (which carries a DispatchCard rendering the parent's goal). That
    card must not count as "this turn's prompt is on screen": the child's own
    `[Decision from ...]` line still has to hydrate, exactly once."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
await openClean(w);
const parent = w.feed.turns.get('task_disp_tt');
const hasCard = Boolean(parent.dispatchCard);
w.feed.linkResumedTurn('DEC1', parent, 'top_talent', 'sess_tt_1');
const child = {
  task_id: 'DEC1', session_id: 'sess_tt_1', specialist: 'top_talent',
  kind: 'ingress', status: 'running', prompt: '[Decision from web: approve]',
  sender: 'user', sender_specialist: '', parent_task_id: 'task_disp_tt',
  created_at: '2026-12-16T16:47:00Z', first_seq: 300, last_seq: 310,
};
const missing = w.feed.hasMissingSnapshotPrompt(child);
const snap = {
  latest_seq: 310, turns: [child], events: [], has_more_turns: false,
};
w.feed.reconcileHistory(snap, {});
await settle();
w.feed.reconcileHistory(snap, {});
await settle();
const decisionLines = parent.userInputs
  .filter((i) => String(i.text || '').includes('[Decision from web: approve]'))
  .length;
process.stdout.write(JSON.stringify({ hasCard, missing, decisionLines }));
"""
    )
    assert out["hasCard"] is True, out
    assert out["missing"] is True, out
    assert out["decisionLines"] == 1, out
