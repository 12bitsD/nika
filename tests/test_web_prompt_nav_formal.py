"""Exhaustive BFS model checking & mutation testing for Web 'missing user input'.

Drives the real production ES modules (ThreadNavigator, ThreadSession, AgentBar,
FeedView, PromptNavigator, threadStore) in Node across interleavings of:
  - cold open / reload / loadEarlier (40-turn window backfill)
  - global SSE stamp bumps and DB epoch switches (retired-epoch /history race)
  - live SSE frames that materialize a provisional shell TurnView before its prompt
  - agent tab switches and requestAnimationFrame flushes

Invariants checked on every reachable state:
  I1 (Prompt durability): once a /history or ?before_turn response containing the
      user's ingress turn U has been processed for the current feed, U's TurnView
      must carry U's prompt (never left as an empty shell or missing turn).
  I2 (Rail/feed consistency at quiescence): when no fetch/rAF is pending and U is
      in the feed while focus == 'main', PromptNavigator must list U with count '1'.
  I3 (Epoch monotonicity): threadStore.epoch is never rolled back into
      threadStore.retiredEpochs by an older /history snapshot.

Mutation tests re-run the exact same BFS against minimally mutated copies of the
production modules and require a shortest counterexample for each mutant.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections import deque
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

from tests.support import REPO_ROOT, STATIC_URI, WEB_DOM_STUB

_STATIC_DIR = REPO_ROOT / "src/nika/web/static"
_MAX_DEPTH = 7

_REAL_BFS_JS = r"""
const VARIANTS = JSON.parse(process.env.BFS_VARIANTS);
const MAX_DEPTH = Number(process.env.BFS_MAX_DEPTH || 7);

async function runVariant(label, staticDir) {
  const { FeedView } = await import(staticDir + '/turns.js');
  const { AgentBar } = await import(staticDir + '/agent_bar.js');
  const { PromptNavigator } = await import(staticDir + '/prompt_nav.js');
  const { ThreadSession } = await import(staticDir + '/session.js');
  const { ThreadNavigator } = await import(staticDir + '/thread_nav.js');
  const { ThreadListModel } = await import(staticDir + '/sidebar.js');
  const { threadStore } = await import(staticDir + '/thread_store.js');

  let rafs = new Map();
  let nextRafId = 1;
  let timers = new Map();
  let nextTimerId = 1;
  globalThis.setTimeout = (fn, ms = 0) => {
    const id = nextTimerId++;
    timers.set(id, { fn, ms });
    return id;
  };
  globalThis.clearTimeout = (id) => { timers.delete(id); };
  globalThis.setInterval = () => nextTimerId++;
  globalThis.clearInterval = () => {};
  globalThis.requestAnimationFrame = (fn) => {
    const id = nextRafId++;
    rafs.set(id, fn);
    return id;
  };
  globalThis.cancelAnimationFrame = (id) => { rafs.delete(id); };
  globalThis.history = { replaceState() {} };
  globalThis.location = { hash: '#web:A' };

  function threadData(full) {
    const u = {
      task_id: 'U', session_id: 'S_main', specialist: 'main', kind: 'ingress',
      status: 'done', prompt: 'hi from user', sender: 'user', sender_specialist: '',
      created_at: '2026-12-16T16:39:31Z', updated_at: '2026-12-16T16:42:17Z',
      parent_task_id: '', first_seq: 11, last_seq: 40,
    };
    const d1 = {
      task_id: 'D1', session_id: 'S_tt', specialist: 'top_talent', kind: 'dispatch',
      status: 'running', prompt: 'task top_talent', sender: 'agent', sender_specialist: 'main',
      created_at: '2026-12-16T16:41:38Z', updated_at: '2026-12-16T16:41:38Z',
      parent_task_id: 'U', first_seq: 50, last_seq: 60,
      dispatch: { goal: 'task top_talent', mode: 'async' },
    };
    const d2 = {
      task_id: 'D2', session_id: 'S_ev', specialist: 'eval', kind: 'dispatch',
      status: 'running', prompt: 'task eval', sender: 'agent', sender_specialist: 'main',
      created_at: '2026-12-16T16:41:39Z', updated_at: '2026-12-16T16:41:39Z',
      parent_task_id: 'U', first_seq: 55, last_seq: 65,
      dispatch: { goal: 'task eval', mode: 'async' },
    };
    const agents = [
      { specialist: 'main', session_id: 'S_main', status: 'done', task_id: 'U' },
      { specialist: 'top_talent', session_id: 'S_tt', status: 'running', task_id: 'D1' },
      { specialist: 'eval', session_id: 'S_ev', status: 'running', task_id: 'D2' },
    ];
    return {
      epoch: 'E0', activity_seq: 100, latest_seq: 70, last_read_seq: 0,
      has_more_turns: !full, total_turns: 42, execution_mode: 'normal',
      focus_specialist: 'main',
      thread: { thread_key: 'web:A', title: 'A', updated_at: '2026-12-16T16:42:20Z' },
      turns: full ? [u, d1, d2] : [d1, d2],
      events: [
        { seq: 60, thread_key: 'web:A', task_id: 'D1', session_id: 'S_tt', specialist: 'top_talent', kind: 'step', created_at: '2026-12-16T16:41:40Z', payload: { step: 1, status: 'running', channel: 'tool_call', name: 'bash' } },
        { seq: 65, thread_key: 'web:A', task_id: 'D2', session_id: 'S_ev', specialist: 'eval', kind: 'step', created_at: '2026-12-16T16:41:40Z', payload: { step: 1, status: 'running', channel: 'tool_call', name: 'bash' } },
      ],
      agents,
      dispatch_tasks: [],
    };
  }

  function buildWorld() {
    threadStore.reset();
    threadStore.adoptEpoch('E0');
    rafs = new Map();
    timers = new Map();
    const fetches = [];
    const esList = [];
    let uInHistory = false;
    let serverEpoch = 'E0';
    let coldWindowPending = false;
    let nav = null;
    const model = new ThreadListModel();
    model.setThreads(
      [{ thread_key: 'web:A', title: 'A', updated_at: '2026-12-16T16:42:20Z' }],
      '', [], {},
    );
    const agentBar = new AgentBar(fakeDoc, new FakeEl(), {
      onFocus: () => { feed.applyFilter(); feed.syncRunning(); },
      onSession: () => { feed.applyFilter(); },
    });
    const api = (url, opts = {}) => new Promise((resolve) => {
      const isHistory = String(url).endsWith('/history');
      const full = isHistory ? !coldWindowPending : true;
      if (isHistory) coldWindowPending = false;
      fetches.push({
        url: String(url), opts, resolve, done: false, full,
        epoch: threadStore.epoch || 'E0',
      });
    });
    globalThis.fetch = (url, opts) => api(url, opts);
    const feed = makeFeedView(FeedView, {
      activeAgent: () => agentBar.focus,
      activeSession: () => agentBar.activeSessionId(),
      currentThread: () => 'web:A',
      api,
      onSwitchSpecialist: (sp) => agentBar.switchTo(sp),
    }, new FakeEl('main'));
    const promptNav = new PromptNavigator(
      fakeDoc, feed.feedEl, fakeDoc.getElementById('promptNav'), {},
    );
    feed.hooks.onPromptIndex = () => promptNav.sync(feed);
    const session = new ThreadSession({
      fetchImpl: api,
      eventSourceFactory: (url) => {
        const es = {
          url, onopen: null, onmessage: null, onerror: null, closed: false,
          close() { this.closed = true; },
        };
        esList.push(es);
        return es;
      },
    });
    const noop = () => {};
    nav = new ThreadNavigator('web:A', {
      doc: fakeDoc, model,
      sidebar: { findScrollable: () => null },
      feed, session, agentBar, api,
      composer: {
        activateThread: noop, focus: noop,
        drafts: { saved: new Map(), failed: new Map() },
        attachmentsFor: () => [],
      },
      palette: { close: noop, isOpen: () => false },
      groupMenu: { close: noop },
      isMobile: () => false, setMobilePage: noop,
    });
    nav.syncTitlebar = noop;
    nav.renderLists = noop;
    nav.syncRunningUi = noop;

    function pendingByKind(kind) {
      return fetches.findIndex((f) => {
        if (f.done) return false;
        if (kind === 'history') return f.url.endsWith('/history');
        if (kind === 'earlier') return f.url.includes('before_turn=');
        if (kind === 'agents') return f.url.includes('agents_only=1');
        if (kind === 'threads') return f.url.startsWith('/api/threads?');
        return false;
      });
    }

    async function step(act) {
      const [type, arg] = act;
      if (type === 'open') {
        uInHistory = false;
        coldWindowPending = true;
        void nav.open('web:A');
      } else if (type === 'reload') {
        uInHistory = false;
        coldWindowPending = false;
        threadStore.noteLifecycle('web:A', 200);
        void nav.reloadCurrent();
      } else if (type === 'load_earlier') {
        const oldest = feed.oldestTurnId();
        if (oldest) void nav.loadEarlier(oldest);
      } else if (type === 'global_sse') {
        threadStore.noteLifecycle('web:A', 210);
      } else if (type === 'global_epoch') {
        // A background poll adopts the post-restart epoch E1 and latches U as
        // terminal while an in-flight /history snapshot is still on E0.
        serverEpoch = 'E1';
        threadStore.applyGlobalSnapshot({
          epoch: 'E1', cursor: 300,
          tasks: [{ thread_key: 'web:A', task_id: 'U', specialist: 'main', status: 'done' }],
        });
      } else if (type === 'live_u') {
        const es = esList.filter((e) => !e.closed).at(-1);
        if (!es || !es.onmessage) return;
        const ev = arg === 'started'
          ? { seq: 501, thread_key: 'web:A', task_id: 'U', session_id: 'S_main', specialist: 'main', kind: 'task_started', created_at: '2026-12-16T16:39:31Z', payload: { status: 'running', kind: 'ingress', sender: 'user', prompt: 'hi from user' } }
          : { seq: 502, thread_key: 'web:A', task_id: 'U', session_id: 'S_main', specialist: 'main', kind: 'text_delta', created_at: '2026-12-16T16:39:35Z', payload: { step: 1, delta: 'thinking' } };
        es.onmessage({ data: JSON.stringify(ev) });
      } else if (type === 'resolve') {
        const idx = pendingByKind(arg);
        if (idx < 0) return;
        const f = fetches[idx];
        f.done = true;
        if (arg === 'history') {
          const d = threadData(f.full);
          d.epoch = f.epoch || serverEpoch;
          f.resolve({ ok: true, status: 200, json: async () => d });
          for (let k = 0; k < 8; k++) await Promise.resolve();
          if (f.full) uInHistory = true;
        } else if (arg === 'earlier') {
          const d = threadData(true);
          f.resolve({
            ok: true, status: 200,
            json: async () => ({ ...d, turns: [d.turns[0]], events: [], has_more_turns: false }),
          });
          for (let k = 0; k < 8; k++) await Promise.resolve();
          uInHistory = true;
        } else if (arg === 'agents') {
          const d = threadData(true);
          f.resolve({
            ok: true, status: 200,
            json: async () => ({ epoch: serverEpoch, activity_seq: 100, agents: d.agents, focus_specialist: 'main' }),
          });
        } else {
          f.resolve({ ok: true, status: 200, json: async () => ({ epoch: serverEpoch, threads: [] }) });
        }
      } else if (type === 'switch') {
        if (agentBar.buttons.has(arg)) void agentBar.switchTo(arg);
      } else if (type === 'raf') {
        const list = [...rafs.values()];
        rafs.clear();
        for (const fn of list) fn();
      }
      for (let k = 0; k < 8; k++) await Promise.resolve();
    }

    function observe() {
      const u = feed.turns.get('U');
      const hasPrompt = Boolean(
        u && u.userInputs.some((i) => (i.source?.role || 'user') === 'user'),
      );
      const vis = Boolean(u && feed.isTurnVisible(u));
      const inNav = promptNav.items.some((e) => e.view.key === 'U');
      const cnt = promptNav.count.textContent;
      const peers = promptNav.peerItems.length;
      const pendH = pendingByKind('history') >= 0;
      const pendE = pendingByKind('earlier') >= 0;
      const quiescent = !pendH && !pendE && pendingByKind('agents') < 0 && rafs.size === 0;
      const epochRegressed =
        threadStore.retiredEpochs.has(serverEpoch)
        || threadStore.retiredEpochs.has(threadStore.epoch);
      let violation = null;
      if (epochRegressed) violation = 'I3_epoch_regressed';
      else if (uInHistory && !hasPrompt) violation = 'I1_prompt_lost';
      else if (
        quiescent && uInHistory && agentBar.focus === 'main'
        && (!vis || !inNav || cnt !== '1')
      ) violation = 'I2_rail_inconsistent';
      return {
        violation,
        detail: {
          uInHistory, hasPrompt, vis, inNav, cnt, peers,
          focus: agentBar.focus,
          epoch: threadStore.epoch,
          uState: !u ? 'absent' : (hasPrompt ? 'hydrated' : 'shell'),
        },
      };
    }

    function sig() {
      const obs = observe().detail;
      const u = feed.turns.get('U');
      const pend = ['history', 'earlier', 'agents', 'threads']
        .map((k) => (pendingByKind(k) >= 0 ? k[0] : '-')).join('');
      return JSON.stringify([
        obs.uInHistory, obs.uState, obs.focus, obs.inNav ? 1 : 0, obs.cnt, obs.peers,
        pend, Boolean(feed.inner && feed.turns.size), rafs.size > 0 ? 1 : 0,
        u && u.isHistorical ? 1 : 0,
        threadStore.epoch, threadStore.threadStamp('web:A') > 0 ? 1 : 0,
      ]);
    }

    function actions() {
      const acts = [];
      const esLive = esList.some((e) => !e.closed);
      if (pendingByKind('history') < 0) acts.push(['open'], ['reload']);
      if (pendingByKind('history') >= 0) acts.push(['resolve', 'history']);
      if (pendingByKind('earlier') >= 0) acts.push(['resolve', 'earlier']);
      if (pendingByKind('agents') >= 0) acts.push(['resolve', 'agents']);
      if (pendingByKind('threads') >= 0) acts.push(['resolve', 'threads']);
      if (esLive && pendingByKind('history') < 0) {
        acts.push(['live_u', 'delta'], ['live_u', 'started']);
        if (!uInHistory && pendingByKind('earlier') < 0) acts.push(['load_earlier']);
      }
      acts.push(['global_sse']);
      if (threadStore.epoch === 'E0') acts.push(['global_epoch']);
      for (const sp of ['main', 'eval', 'top_talent']) {
        if (agentBar.buttons.has(sp) && agentBar.focus !== sp) acts.push(['switch', sp]);
      }
      if (rafs.size) acts.push(['raf']);
      return acts;
    }

    function cleanup() {
      try { feed.reset(); } catch {}
      try { session.close(); } catch {}
      timers.clear();
      rafs.clear();
      fetches.length = 0;
    }

    return { step, observe, sig, actions, cleanup };
  }

  async function replay(trace) {
    const w = buildWorld();
    for (const act of trace) {
      await w.step(act);
    }
    return w;
  }

  let frontier = [[]];
  const seen = new Set();
  {
    const w = await replay([]);
    seen.add(w.sig());
    w.cleanup();
  }
  let transitions = 0;
  let violatingStates = 0;
  let firstCE = null;

  for (let depth = 0; depth < MAX_DEPTH && frontier.length; depth++) {
    const next = [];
    for (const trace of frontier) {
      for (const a of (await replay(trace)).actions()) {
        const t2 = [...trace, a];
        const w = await replay(t2);
        transitions++;
        const obs = w.observe();
        const sg = w.sig();
        w.cleanup();
        if (obs.violation) {
          violatingStates++;
          if (!firstCE) firstCE = { trace: t2, violation: obs.violation, detail: obs.detail };
          continue;
        }
        if (!seen.has(sg)) {
          seen.add(sg);
          next.push(t2);
        }
      }
    }
    frontier = next;
  }
  return {
    label,
    states: seen.size + violatingStates,
    nonViolatingStates: seen.size,
    transitions,
    violatingStates,
    shortestCounterexample: firstCE,
  };
}

const results = [];
for (const [label, dir] of VARIANTS) {
  results.push(await runVariant(label, dir));
}
process.stdout.write(JSON.stringify(results));
"""


def _run_real_bfs(variants: list[tuple[str, str]]) -> list[dict[str, Any]]:
    proc = subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            WEB_DOM_STUB + "\n" + _REAL_BFS_JS,
        ],
        capture_output=True,
        text=True,
        timeout=180,
        env={
            **os.environ,
            "BFS_VARIANTS": json.dumps(variants),
            "BFS_MAX_DEPTH": str(_MAX_DEPTH),
        },
    )
    assert proc.returncode == 0, proc.stderr
    return cast(list[dict[str, Any]], json.loads(proc.stdout))


def _copy_static(dst: Path) -> Path:
    target = dst / "static"
    shutil.copytree(_STATIC_DIR, target)
    return target


def _replace_once(path: Path, old: str, new: str) -> None:
    src = path.read_text(encoding="utf-8")
    assert old in src, f"needle missing in {path.name}: {old!r}"
    path.write_text(src.replace(old, new, 1), encoding="utf-8")


def test_real_modules_bfs_zero_violations_and_mutants_killed(
    tmp_path: Path,
) -> None:
    # Mutant A: provisional shell TurnView skipped by loadHistoryTurn early return.
    mut_a = _copy_static(tmp_path / "mut_a")
    _replace_once(
        mut_a / "turns.js",
        "      this.hydrateTurnPrompt(existing, turn);\n",
        "",
    )
    # Mutant B: finishHistory omits the end-of-replay onPromptIndex notification.
    mut_b = _copy_static(tmp_path / "mut_b")
    _replace_once(
        mut_b / "turns.js",
        "    } finally {\n      this.hooks.onPromptIndex?.();\n    }\n  }",
        "    } finally {\n    }\n  }",
    )
    # Mutant C: retired-epoch /history snapshot is swallowed without rendering.
    mut_c = _copy_static(tmp_path / "mut_c")
    _replace_once(
        mut_c / "thread_nav.js",
        "        if (\n          merged.dropped\n",
        "        if (merged.dropped) {\n          return;\n        }\n        if (\n          merged.dropped\n",
    )
    # Mutant D: re-adopting a retired epoch rolls threadStore.epoch backwards.
    mut_d = _copy_static(tmp_path / "mut_d")
    _replace_once(
        mut_d / "thread_nav.js",
        "        if (\n          merged.dropped\n",
        "        if (merged.dropped && data?.epoch) {\n"
        "          threadStore.retiredEpochs.delete(data.epoch);\n"
        "          threadStore.mergeHistoryActivity(tk, data, {});\n"
        "        }\n"
        "        if (\n          merged.dropped\n",
    )

    results = _run_real_bfs(
        [
            ("production", STATIC_URI.rstrip("/")),
            ("mutant_A_no_loadHistoryTurn_hydrate", mut_a.as_uri()),
            ("mutant_B_no_finishHistory_notify", mut_b.as_uri()),
            ("mutant_C_swallow_retired_epoch_history", mut_c.as_uri()),
            ("mutant_D_regress_retired_epoch", mut_d.as_uri()),
        ]
    )
    by_label = {r["label"]: r for r in results}

    prod = by_label["production"]
    assert prod["states"] > 100
    assert prod["violatingStates"] == 0, prod["shortestCounterexample"]

    for label, expected_inv in (
        ("mutant_A_no_loadHistoryTurn_hydrate", "I1_prompt_lost"),
        ("mutant_B_no_finishHistory_notify", "I2_rail_inconsistent"),
        ("mutant_C_swallow_retired_epoch_history", "I1_prompt_lost"),
        ("mutant_D_regress_retired_epoch", "I3_epoch_regressed"),
    ):
        res = by_label[label]
        ce = res["shortestCounterexample"]
        assert res["violatingStates"] > 0, f"{label} survived BFS"
        assert ce is not None
        assert ce["violation"] == expected_inv, (label, ce)

    ce_a = by_label["mutant_A_no_loadHistoryTurn_hydrate"][
        "shortestCounterexample"
    ]
    assert [step[0] for step in ce_a["trace"]] == [
        "open",
        "resolve",
        "live_u",
        "load_earlier",
        "resolve",
    ]
    ce_c = by_label["mutant_C_swallow_retired_epoch_history"][
        "shortestCounterexample"
    ]
    assert [step[0] for step in ce_c["trace"]] == [
        "open",
        "resolve",
        "reload",
        "global_epoch",
        "resolve",
    ]


# --- Abstract FSM cross-check (exact projection of the JS state machine) ---


@dataclass(frozen=True)
class _AbsState:
    u_delivered: bool = False
    u: str = "absent"
    focus: str = "main"
    pend_hist: int = 0
    hist_full: bool = False
    pend_early: int = 0
    sse_live: bool = False
    stamp_bump: bool = False
    new_epoch: bool = False
    rail_u: int = 0
    rail_cnt: str = ""
    rail_peer: int = 0
    raf_dirty: bool = False


def _abs_visible(s: _AbsState, turn: str) -> bool:
    if turn == "U":
        return s.u != "absent" and s.focus == "main"
    if turn == "D1":
        return s.focus in ("main", "top_talent")
    return s.focus in ("main", "eval")


def _abs_sync_rail(s: _AbsState) -> _AbsState:
    u_in = 1 if (s.u == "hydrated" and _abs_visible(s, "U")) else 0
    peers = int(_abs_visible(s, "D1")) + int(_abs_visible(s, "D2"))
    return replace(
        s, rail_u=u_in, rail_cnt="1" if u_in else "", rail_peer=peers
    )


def _abs_step(s: _AbsState, ev: str, *, mutant: str = "") -> list[_AbsState]:
    out: list[_AbsState] = []
    if ev == "open":
        if s.pend_hist:
            return out
        n = replace(
            s,
            u_delivered=False,
            u="absent",
            focus="main",
            pend_hist=1,
            hist_full=False,
            pend_early=0,
            sse_live=False,
            stamp_bump=False,
            raf_dirty=False,
        )
        out.append(_abs_sync_rail(n))
    elif ev == "reload":
        if s.pend_hist:
            return out
        out.append(
            replace(
                s, pend_hist=1, hist_full=True, sse_live=False, stamp_bump=False
            )
        )
    elif ev == "load_earlier":
        if s.sse_live and not s.pend_early and not s.u_delivered:
            out.append(replace(s, pend_early=1))
    elif ev == "global_sse":
        n = replace(s, stamp_bump=True)
        if n != s:
            out.append(n)
        if not s.new_epoch:
            out.append(replace(n, new_epoch=True))
    elif ev == "live_u":
        if s.sse_live and not s.pend_hist:
            if s.u == "absent":
                n = replace(s, u="shell", raf_dirty=True, stamp_bump=True)
                out.append(n)
                out.append(_abs_sync_rail(replace(n, raf_dirty=False)))
            elif not s.stamp_bump:
                out.append(replace(s, stamp_bump=True))
    elif ev == "resolve_history":
        if s.pend_hist:
            has_newer_live = (not s.new_epoch) and s.stamp_bump
            full = s.hist_full
            n = replace(s, pend_hist=0, sse_live=True, stamp_bump=False)
            if not has_newer_live:
                next_u = "hydrated" if full else "absent"
                n = replace(n, u=next_u, u_delivered=full)
            else:
                next_u = s.u
                if full or mutant == "no_hydrate_shell":
                    if mutant != "no_hydrate_shell":
                        next_u = "hydrated"
                    elif next_u == "absent":
                        next_u = "hydrated"
                n = replace(n, u=next_u, u_delivered=s.u_delivered or full)
            if mutant != "skip_finish_notify":
                n = _abs_sync_rail(replace(n, raf_dirty=False))
            else:
                n = replace(n, raf_dirty=False)
            out.append(n)
    elif ev == "resolve_earlier":
        if s.pend_early:
            next_u = s.u if mutant == "no_hydrate_shell" else "hydrated"
            if next_u == "absent":
                next_u = "hydrated"
            n = replace(s, pend_early=0, u=next_u, u_delivered=True)
            out.append(_abs_sync_rail(replace(n, raf_dirty=False)))
    elif ev.startswith("switch:"):
        sp = ev.split(":", 1)[1]
        if sp != s.focus:
            out.append(_abs_sync_rail(replace(s, focus=sp)))
    elif ev == "raf":
        if s.raf_dirty:
            out.append(_abs_sync_rail(replace(s, raf_dirty=False)))
    return out


_ABS_EVENTS = [
    "open",
    "reload",
    "load_earlier",
    "global_sse",
    "live_u",
    "resolve_history",
    "resolve_earlier",
    "switch:main",
    "switch:eval",
    "switch:top_talent",
    "raf",
]


def _abs_violates(s: _AbsState) -> str | None:
    if s.u_delivered and s.u != "hydrated":
        return "I1_prompt_lost"
    if (
        s.pend_hist == 0
        and s.pend_early == 0
        and not s.raf_dirty
        and s.u_delivered
        and s.focus == "main"
        and (s.rail_u != 1 or s.rail_cnt != "1")
    ):
        return "I2_rail_inconsistent"
    return None


def _abs_bfs(mutant: str = "") -> dict:
    init = _abs_sync_rail(_AbsState())
    seen: dict[_AbsState, tuple[_AbsState, str] | None] = {init: None}
    q = deque([init])
    transitions = 0
    violations = 0
    first_ce = None
    while q:
        s = q.popleft()
        v = _abs_violates(s)
        if v:
            violations += 1
            if first_ce is None:
                trace: list[str] = []
                cur = s
                parent = seen[cur]
                while parent is not None:
                    prev, ev = parent
                    trace.append(ev)
                    cur = prev
                    parent = seen[cur]
                first_ce = {"kind": v, "trace": list(reversed(trace))}
        for ev in _ABS_EVENTS:
            for n in _abs_step(s, ev, mutant=mutant):
                transitions += 1
                if n not in seen:
                    seen[n] = (s, ev)
                    q.append(n)
    return {
        "states": len(seen),
        "transitions": transitions,
        "violations": violations,
        "counterexample": first_ce,
    }


def test_abstract_fsm_invariants_and_mutants() -> None:
    fixed = _abs_bfs()
    assert fixed["violations"] == 0, fixed["counterexample"]
    shell_mutant = _abs_bfs(mutant="no_hydrate_shell")
    assert shell_mutant["violations"] > 0
    assert shell_mutant["counterexample"]["kind"] == "I1_prompt_lost"
    notify_mutant = _abs_bfs(mutant="skip_finish_notify")
    assert notify_mutant["violations"] > 0
    assert notify_mutant["counterexample"]["kind"] == "I2_rail_inconsistent"
