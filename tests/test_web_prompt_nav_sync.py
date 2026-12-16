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
  return {{ feed, promptNav, agentBar, nav, session, pendingHist, sseSources }};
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


def test_background_web_switch_sync_does_not_steal_main_focus() -> None:
    """A delayed/replayed/other-window 'switched' SSE echo must not move focus."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
await openClean(w);
const before = w.promptNav.count.textContent;
// No local switch is in flight (switchSeq === 0).
w.agentBar.applyEvent({
  seq: 300, thread_key: TK, kind: 'state_sync', specialist: 'eval',
  payload: { state: 'switched', source: 'web', specialist: 'eval' },
});
process.stdout.write(JSON.stringify({
  before,
  focus: w.agentBar.focus,
  countAfter: w.promptNav.count.textContent,
}));
"""
    )
    assert out["before"] == "1"
    assert out["focus"] == "main"
    assert out["countAfter"] == "1"


def test_retired_epoch_history_does_not_leave_opened_thread_blank() -> None:
    """open() resets the feed before /history returns; a retired-epoch drop
    must not strand the user on an empty feed (where SSE replay then drops the
    terminal main turn's task_started because of its run latch)."""
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
// A concurrent activity poll sees the post-restart epoch (ep2) first, and an
// agents snapshot / dispatch_board sync latches main's already-settled run.
threadStore.adoptEpoch('ep1');
threadStore.adoptEpoch('ep2');
threadStore.latchRun(TK, 'task_ingress_main', {
  status: 'done', seq: 150, specialist: 'main',
});
const p = w.nav.open(TK);
// The /history snapshot was read just before the restart (epoch ep1).
w.pendingHist[w.pendingHist.length - 1].resolve(HIST);
await settle();
// Recovery re-reads /history from the post-restart server (epoch ep2).
const retried = w.pendingHist.length > 1;
if (retried) {
  w.pendingHist[w.pendingHist.length - 1].resolve({ ...HIST, epoch: 'ep2' });
}
await p;
await settle();
// SSE connects and replays any newer events in seq order.
const sse = w.sseSources[w.sseSources.length - 1];
const replay = [
  {
    seq: 100, thread_key: TK, task_id: 'task_ingress_main', session_id: 'sess_main_1',
    specialist: 'main', kind: 'task_started',
    payload: { kind: 'ingress', sender: 'user', status: 'queued', prompt: HIST.turns[0].prompt },
  },
  {
    seq: 160, thread_key: TK, task_id: 'task_disp_tt', session_id: 'sess_tt_1',
    specialist: 'top_talent', kind: 'task_started',
    payload: { kind: 'dispatch', sender: 'agent', sender_specialist: 'main', status: 'queued', prompt: HIST.turns[1].prompt, dispatch: HIST.turns[1].dispatch },
  },
  {
    seq: 161, thread_key: TK, task_id: 'task_disp_eval', session_id: 'sess_eval_1',
    specialist: 'eval', kind: 'task_started',
    payload: { kind: 'dispatch', sender: 'agent', sender_specialist: 'main', status: 'queued', prompt: HIST.turns[2].prompt, dispatch: HIST.turns[2].dispatch },
  },
  ...HIST.events,
].sort((a, b) => a.seq - b.seq);
for (const ev of replay) {
  if (sse && sse.onmessage) sse.onmessage({ data: JSON.stringify(ev) });
}
await settle();
const ingress = w.feed.turns.get('task_ingress_main');
process.stdout.write(JSON.stringify({
  retried,
  turnCount: w.feed.turns.size,
  count: w.promptNav.count.textContent,
  peers: w.promptNav.peerItems.length,
  userInputs: ingress ? ingress.userInputs.length : -1,
}));
"""
    )
    assert out["retried"] is True
    assert out["turnCount"] >= 3
    assert out["userInputs"] == 1
    assert out["count"] == "1"


def test_persistent_retired_epoch_falls_back_to_rendering_snapshot() -> None:
    out = _run_node(
        _HARNESS
        + """
const w = makeWorld();
threadStore.adoptEpoch('ep1');
threadStore.adoptEpoch('ep2');
const p = w.nav.open(TK);
w.pendingHist[0].resolve(HIST);
await settle();
const retried = w.pendingHist.length > 1;
if (retried) w.pendingHist[1].resolve(HIST);
await p;
await settle();
process.stdout.write(JSON.stringify({
  retried,
  turnCount: w.feed.turns.size,
  count: w.promptNav.count.textContent,
}));
"""
    )
    assert out["retried"] is True
    assert out["turnCount"] >= 3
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
