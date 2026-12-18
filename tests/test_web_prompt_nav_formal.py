"""Exhaustive BFS model checking & mutation testing for Web 'missing user input'.

Drives the real production ES modules (ThreadNavigator, ThreadSession, AgentBar,
FeedView, PromptNavigator, threadStore) in Node across interleavings of:
  - cold open / reload / loadEarlier (40-turn window backfill)
  - global SSE stamp bumps and DB epoch switches (including a stuck retired-epoch
    server that keeps answering with an already-retired epoch)
  - bounded backoff revalidation timers
  - live SSE frames that materialize a provisional shell TurnView before its prompt
  - agent tab switches and requestAnimationFrame flushes

Invariants checked on every reachable state:
  I1 (Prompt durability): once a /history or ?before_turn response containing the
      user's ingress turn U has been processed for the current feed, U's TurnView
      must carry U's prompt (never left as an empty shell or missing turn).
  I2 (Rail/feed consistency at quiescence): when no fetch/rAF is pending and the
      user turns (U, U2) are in the feed while focus == 'main', PromptNavigator
      must list U with total count '2'.
  I3 (Epoch monotonicity): neither threadStore.epoch nor the newest server epoch
      is ever rolled back into threadStore.retiredEpochs.
  I4 (Session & revalidation bounds): retired-epoch handling never resets the
      session generation/cursor (no begin()), and total /history requests stay
      bounded even when the server keeps returning a retired epoch.
  I5 (Cursor monotonicity within a generation): session.lastSeq never drops below
      a /history latest_seq already applied to the current session generation.
  I6 (Shell settlement): once U has been delivered as a terminal turn in /history,
      a provisional shell TurnView for U is settled (terminal === true, final body
      rendered, and removed from activeTasks).
  I7 (Reading state preserved): background /history revalidation/reload never
      resets domReady to false or forces a READING scroller back to PINNED.
  I8 (Approval turns unpolluted): a live need_decision turn keeps exactly one
      original prompt across history backfills, and a provisional shell
      backfilled with need_decision exposes its pending approval.
  I9 (Revalidation survives SSE drop): an SSE error while a revalidation timer
      is pending never cancels/replaces that history revalidation timer.
  I10 (Open-turn convergence): a hydrated running/approval turn converges to its
      authoritative terminal/approval snapshot on full /history refresh
      (clearing activeTasks, stale approvals, and syncing dispatch cards).
  I11 (No zombie activeTasks): a stale loadEarlier page never re-adds a turn
      already settled by live SSE back into activeTasks.
  I12 (Revalidation liveness): once retired-epoch revalidation has started and
      retries remain, a stale /history epoch never leaves the session without
      either a pending /history request or an armed revalidation timer.
  I13 (No ghost turns): a full current-epoch /history refresh prunes turns
      forked/rolled back on the server while keeping older/optimistic/live turns.
  I14 (No approval resurrection): a locally decided turn never regresses to
      need_decision/waitingTasks when a stale pre-decision snapshot replays.
  I15 (Cross-thread isolation): a slow loadEarlier response never injects turns
      from thread A into thread B's feed.
  I16 (Approval replay idempotency): replaying an already-displayed approval_id
      never bumps approvalSeq or replaces the approval object.
  I17 (Pagination frontier preserved): once loadEarlier reaches the start of the
      thread, a background tail refresh never re-inserts the load-earlier button.
  I18 (Second approval converges): when a task raises approval #1, is approved
      while offline, and raises approval #2 with the same approval_id, snapshot
      replay applies decided then need_decision in seq order (never pre-advancing
      lastSeq past snapshot events).
  I19 (Folded resume converges): a resumed [Decision ...] child shares its
      parent's TurnView, hydrates its prompt once even without task_started,
      stays open while the child runs, and settles once the child finishes.

Mutation tests re-run the exact same BFS against minimally mutated copies of the
production modules and require a shortest counterexample for each mutant.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

from tests.support import REPO_ROOT, STATIC_URI, WEB_DOM_STUB
from tests.support import run_web_module as _run_node

_STATIC_DIR = REPO_ROOT / "src/nika/web/static"
_MAX_DEPTH = 7

_REAL_BFS_JS = r"""
const VARIANTS = JSON.parse(process.env.BFS_VARIANTS);
const MAX_DEPTH = Number(process.env.BFS_MAX_DEPTH || 7);
const PROFILE = process.env.BFS_PROFILE || 'core';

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
    timers.set(id, { fn, ms, stack: new Error().stack || '' });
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

  function threadData(full, { finished = false, forked = false, reapproved = false, resumed = false, steered = false, lateSteerD1 = false, retryD1 = false, foldD1 = false, lateSteerSeq = 522, headSeq = 45 } = {}) {
    const u = {
      task_id: 'U', session_id: 'S_main', specialist: 'main', kind: 'ingress',
      status: finished ? 'done' : 'running', prompt: 'hi from user', sender: 'user', sender_specialist: '',
      created_at: '2026-12-16T16:39:31Z', updated_at: '2026-12-16T16:42:17Z',
      completed_at: finished ? '2026-12-16T16:42:17Z' : undefined,
      parent_task_id: '', first_seq: 501, last_seq: finished ? 530 : 505,
    };
    const d1 = {
      task_id: 'D1', session_id: 'S_tt', specialist: 'top_talent', kind: 'dispatch',
      status: finished ? 'done' : 'running', report_status: finished ? 'done' : '',
      summary_preview: finished ? 'd1 report summary' : '',
      prompt: 'task top_talent', sender: 'agent', sender_specialist: 'main',
      created_at: '2026-12-16T16:41:38Z', updated_at: '2026-12-16T16:41:38Z',
      parent_task_id: 'U', first_seq: 30, last_seq: finished ? 551 : 35,
      dispatch: { goal: 'task top_talent', mode: 'async' },
    };
    const d2 = {
      task_id: 'D2', session_id: 'S_ev', specialist: 'eval', kind: 'dispatch',
      status: 'running', prompt: 'task eval', sender: 'agent', sender_specialist: 'main',
      created_at: '2026-12-16T16:41:39Z', updated_at: '2026-12-16T16:41:39Z',
      parent_task_id: 'U', first_seq: 32, last_seq: 36,
      dispatch: { goal: 'task eval', mode: 'async' },
    };
    const agents = [
      { specialist: 'main', session_id: 'S_main', status: finished ? 'done' : 'running', task_id: 'U' },
      { specialist: 'top_talent', session_id: 'S_tt', status: finished ? 'done' : 'running', task_id: 'D1' },
    ];
    if (!forked) {
      agents.push({ specialist: 'eval', session_id: 'S_ev', status: 'running', task_id: 'D2' });
    }
    const u2 = {
      task_id: 'U2', session_id: 'S_main', specialist: 'main', kind: 'ingress',
      status: finished ? 'done' : 'need_decision', prompt: 'second user question', sender: 'user', sender_specialist: '',
      created_at: '2026-12-16T16:39:45Z', updated_at: '2026-12-16T16:42:19Z',
      completed_at: finished ? '2026-12-16T16:42:25Z' : undefined,
      parent_task_id: '', first_seq: 531, last_seq: finished ? 540 : 534,
    };
    const events = [
      { seq: 35, thread_key: 'web:A', task_id: 'D1', session_id: 'S_tt', specialist: 'top_talent', kind: 'step', created_at: '2026-12-16T16:41:40Z', payload: { step: 1, status: 'running', channel: 'tool_call', name: 'bash' } },
    ];
    if (!forked) {
      events.push({ seq: 36, thread_key: 'web:A', task_id: 'D2', session_id: 'S_ev', specialist: 'eval', kind: 'step', created_at: '2026-12-16T16:41:40Z', payload: { step: 1, status: 'running', channel: 'tool_call', name: 'bash' } });
    }
    if (full) {
      if (finished) {
        events.unshift(
          { seq: 503, thread_key: 'web:A', task_id: 'U', session_id: 'S_main', specialist: 'main', kind: 'text_delta', created_at: '2026-12-16T16:39:33Z', payload: { step: 1, delta: 'Hello' } },
          { seq: 506, thread_key: 'web:A', task_id: 'U', session_id: 'S_main', specialist: 'main', kind: 'text_delta', created_at: '2026-12-16T16:39:36Z', payload: { step: 2, delta: 'Hello\n\nWorld' } },
          { seq: 530, thread_key: 'web:A', task_id: 'U', session_id: 'S_main', specialist: 'main', kind: 'final', created_at: '2026-12-16T16:42:17Z', payload: { text: 'final answer from main' } },
          { seq: 540, thread_key: 'web:A', task_id: 'U2', session_id: 'S_main', specialist: 'main', kind: 'final', created_at: '2026-12-16T16:42:25Z', payload: { text: 'u2 decided answer' } },
        );
      } else {
        events.unshift(
          { seq: 503, thread_key: 'web:A', task_id: 'U', session_id: 'S_main', specialist: 'main', kind: 'text_delta', created_at: '2026-12-16T16:39:34Z', payload: { step: 1, delta: 'Hello world' } },
          { seq: 504, thread_key: 'web:A', task_id: 'U', session_id: 'S_main', specialist: 'main', kind: 'text_delta', created_at: '2026-12-16T16:39:35Z', payload: { step: 2, delta: 'Hello world\n\nStep two' } },
          { seq: 505, thread_key: 'web:A', task_id: 'U', session_id: 'S_main', specialist: 'main', kind: 'step', created_at: '2026-12-16T16:39:36Z', payload: { step: 2, status: 'running' } },
          { seq: 534, thread_key: 'web:A', task_id: 'U2', session_id: 'S_main', specialist: 'main', kind: 'need_decision', created_at: '2026-12-16T16:39:46Z', payload: { approval_id: 'AP2', text: 'continue?' } },
        );
      }
    }
    if (full && steered && !finished) {
      events.push(
        { seq: 537, thread_key: 'web:A', task_id: 'U2', session_id: 'S_main', specialist: 'main', kind: 'state_sync', created_at: '2026-12-16T16:42:22Z', payload: { state: 'steered', text: 'steer note' } },
      );
    }
    if (full && reapproved && !finished) {
      u2.status = 'need_decision';
      u2.last_seq = 538;
      events.push(
        { seq: 507, thread_key: 'web:A', task_id: 'U', session_id: 'S_main', specialist: 'main', kind: 'need_decision', created_at: '2026-12-16T16:39:37Z', payload: { approval_id: 'APU', text: 'Hello world\n\nStep two' } },
        { seq: 508, thread_key: 'web:A', task_id: 'U', session_id: 'S_main', specialist: 'main', kind: 'state_sync', created_at: '2026-12-16T16:39:38Z', payload: { state: 'decided', decision: 'approve' } },
        { seq: 509, thread_key: 'web:A', task_id: 'U', session_id: 'S_main', specialist: 'main', kind: 'text_delta', created_at: '2026-12-16T16:39:39Z', payload: { step: 3, delta: 'Hello world\n\nStep two\n\nMore work' } },
        { seq: 536, thread_key: 'web:A', task_id: 'U2', session_id: 'S_main', specialist: 'main', kind: 'state_sync', created_at: '2026-12-16T16:42:21Z', payload: { state: 'decided', decision: 'approve' } },
        { seq: 538, thread_key: 'web:A', task_id: 'U2', session_id: 'S_main', specialist: 'main', kind: 'need_decision', created_at: '2026-12-16T16:42:23Z', payload: { approval_id: 'AP2', text: 'second approval?' } },
      );
    }
    if (full && lateSteerD1 && !retryD1) {
      d1.status = 'done';
      d1.last_seq = lateSteerSeq;
      events.push(
        { seq: lateSteerSeq, thread_key: 'web:A', task_id: 'D1', session_id: 'S_tt', specialist: 'top_talent', kind: 'state_sync', created_at: '2026-12-16T16:43:05Z', payload: { state: 'steered', text: 'd1 late steer' } },
      );
    }
    if (full && retryD1) {
      // In-place retry of terminal D1: started_at stays older than settledAt,
      // while the snapshot row is active with a newer last_seq.
      d1.status = 'running';
      d1.last_seq = 570;
      d1.started_at = '2026-12-16T16:42:50Z';
      d1.updated_at = '2026-12-16T16:43:20Z';
      events.push(
        { seq: 570, thread_key: 'web:A', task_id: 'D1', session_id: 'S_tt', specialist: 'top_talent', kind: 'text_delta', created_at: '2026-12-16T16:43:20Z', payload: { step: 2, delta: 'retry tail' } },
      );
    }
    const turns = full ? [u, u2, d1] : [d1];
    if (!forked) turns.push(d2);
    if (full && !forked) {
      if (PROFILE === 'extended') turns.push({
        task_id: 'U0', session_id: 'S_main', specialist: 'main', kind: 'ingress',
        status: 'done', prompt: 'same second older', sender: 'user', sender_specialist: '',
        created_at: '2026-12-16T16:41:38Z', updated_at: '2026-12-16T16:41:38Z',
        completed_at: '2026-12-16T16:41:38Z', parent_task_id: '', first_seq: 20, last_seq: 24,
      });
      if (PROFILE === 'extended') turns.push({
        task_id: 'C1', session_id: 'S_ev', specialist: 'eval', kind: 'consult',
        status: 'done', prompt: 'consult prompt', sender: 'consult', sender_specialist: 'eval',
        created_at: '2026-12-16T16:40:10Z', updated_at: '2026-12-16T16:40:12Z',
        completed_at: '2026-12-16T16:40:12Z', parent_task_id: '', first_seq: 37, last_seq: 38,
      });
      if (PROFILE === 'extended') events.push(
        { seq: 37, thread_key: 'web:A', task_id: 'C1', session_id: 'S_ev', specialist: 'eval', kind: 'task_started', created_at: '2026-12-16T16:40:10Z', payload: { kind: 'consult', prompt: 'consult prompt', sender: 'consult', sender_specialist: 'eval' } },
        { seq: 38, thread_key: 'web:A', task_id: 'C1', session_id: 'S_ev', specialist: 'eval', kind: 'final', created_at: '2026-12-16T16:40:12Z', payload: { text: 'consult done' } },
      );
      if (PROFILE === 'extended' && !finished && !retryD1) {
        events.push(
          { seq: 545, thread_key: 'web:A', task_id: 'D2', session_id: 'S_ev', specialist: 'eval', kind: 'text_delta', created_at: '2026-12-16T16:42:30Z', payload: { step: 1, attempt: 1, delta: 'OK' } },
          { seq: 546, thread_key: 'web:A', task_id: 'D2', session_id: 'S_ev', specialist: 'eval', kind: 'text_delta', created_at: '2026-12-16T16:42:31Z', payload: { step: 2, attempt: 1, delta: 'OK, next', first_seq: 546 } },
        );
        if (reapproved) {
          events.pop();
          events.push(
            { seq: 546, thread_key: 'web:A', task_id: 'D2', session_id: 'S_ev', specialist: 'eval', kind: 'text_delta', created_at: '2026-12-16T16:42:31Z', payload: { step: 2, attempt: 1, delta: 'OK, ne', first_seq: 546 } },
            { seq: 547, thread_key: 'web:A', task_id: 'D2', session_id: 'S_ev', specialist: 'eval', kind: 'text_delta', created_at: '2026-12-16T16:42:32Z', payload: { step: 2, attempt: 1, delta: 'OK\n\nOK, next done', first_seq: 545 } },
          );
        }
      }
      if (foldD1 && !finished) {
        d1.status = 'done';
        d1.last_seq = 570;
        turns.push({
          task_id: 'D4', session_id: 'S_tt', specialist: 'top_talent', kind: 'ingress',
          status: 'running', prompt: '[Decision from web: orphan]', sender: 'user',
          sender_specialist: '', parent_task_id: 'D_PARENT_MISSING',
          created_at: '2026-12-16T16:43:32Z', updated_at: '2026-12-16T16:43:33Z',
          first_seq: 573, last_seq: 574,
        });
        turns.push({
          task_id: 'D3', session_id: 'S_tt', specialist: 'top_talent', kind: 'ingress',
          status: 'running', prompt: '[Decision from web: approve]', sender: 'user',
          sender_specialist: '', parent_task_id: 'D1',
          created_at: '2026-12-16T16:43:30Z', updated_at: '2026-12-16T16:43:31Z',
          first_seq: 571, last_seq: 572,
        });
      }
      if (PROFILE === 'extended' && finished) {
        events.push(
          { seq: 544, thread_key: 'web:A', task_id: 'D2', session_id: 'S_ev', specialist: 'eval', kind: 'error', created_at: '2026-12-16T16:42:40Z', payload: { error: 'd2 failed' } },
        );
      }
    }
    if (full && resumed) {
      u2.status = 'done';
      u2.last_seq = 536;
      u2.completed_at = '2026-12-16T16:42:21Z';
      turns.push({
        task_id: 'U3', session_id: 'S_main', specialist: 'main', kind: 'ingress',
        status: finished ? 'done' : 'need_decision', prompt: '[Decision from web: approve]',
        sender: 'user', sender_specialist: '', parent_task_id: 'U2',
        created_at: '2026-12-16T16:43:00Z', updated_at: '2026-12-16T16:43:10Z',
        completed_at: finished ? '2026-12-16T16:43:10Z' : undefined,
        first_seq: 541, last_seq: finished ? 548 : 547,
      });
      events.push(
        { seq: 536, thread_key: 'web:A', task_id: 'U2', session_id: 'S_main', specialist: 'main', kind: 'state_sync', created_at: '2026-12-16T16:42:21Z', payload: { state: 'decided', decision: 'approve' } },
      );
      if (finished) {
        events.push({ seq: 548, thread_key: 'web:A', task_id: 'U3', session_id: 'S_main', specialist: 'main', kind: 'final', created_at: '2026-12-16T16:43:10Z', payload: { text: 'resumed child done' } });
      } else {
        events.push({ seq: 547, thread_key: 'web:A', task_id: 'U3', session_id: 'S_main', specialist: 'main', kind: 'need_decision', created_at: '2026-12-16T16:43:08Z', payload: { approval_id: 'AP3', text: 'child approval?' } });
      }
    }
    const latest = !full
      ? headSeq
      : Math.max(
        forked ? 560 : (finished ? 555 : 534),
        reapproved && !finished ? 540 : 0,
        resumed ? (finished ? 548 : 543) : 0,
        retryD1 ? 570 : (foldD1 ? 572 : (lateSteerD1 ? lateSteerSeq : 0)),
        headSeq,
      );
    return {
      epoch: 'E0', activity_seq: 100, latest_seq: latest, last_read_seq: 0,
      tailTurnIds: (full && foldD1 ? turns.filter((t) => !['U0', 'C1'].includes(t.task_id)) : turns).map((t) => t.task_id),
      has_more_turns: !full, total_turns: 42, execution_mode: 'normal',
      focus_specialist: 'main',
      thread: { thread_key: 'web:A', title: 'A', updated_at: '2026-12-16T16:42:20Z' },
      turns,
      events,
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
    let u2ApprovalExpected = false;
    let readingViolation = null;
    let userReading = false;
    let sseCancelledTimer = false;
    let serverCaughtUp = false;
    let serverFinished = false;
    let serverHeadSeq = 45;
    let serverForked = false;
    let serverReapproved = false;
    let serverResumed = false;
    let reapproveServed = false;
    let resumeServed = false;
    let uTerminalServed = false;
    let u2ClearedServed = false;
    let d1DoneServed = false;
    let d2ForkServed = false;
    let d1SettledLive = false;
    let serverLateSteerD1 = false;
    let lateSteerSeq = 522;
    let serverRetryD1 = false;
    let lateSteerD1Served = false;
    let retryD1Served = false;
    let d2ErrReplayed = false;
    let u0Rendered = false;
    let d1ReconciledLate = false;
    let serverFoldD1 = false;
    let d1FoldServed = false;
    let d2DeltasServed = false;
    let d2OverlapSent = false;
    let perTurnRewindDone = false;
    let d2Step3OkSent = false;
    let d1LiveSeq = 0;
    let d2LiveSeq = 0;
    let u2DecidedLive = false;
    let u2Steered = false;
    let u2LiveApprovalSeq = -1;
    let u2LiveDecisionSeen = false;
    let paginationReachedStart = false;
    let sseErrors = 0;
    let exhaustedStaleSeen = false;
    let stuckAfterRecoverySse = false;
    let clientEpoch = 'E0';
    let coldWindowPending = false;
    let historyRequests = 0;
    let explicitGen = 0;
    let seqFloor = 0;
    let seqFloorGen = 0;
    let nav = null;
    const model = new ThreadListModel();
    model.setThreads(
      [
        { thread_key: 'web:A', title: 'A', updated_at: '2026-12-16T16:42:20Z' },
        { thread_key: 'web:B', title: 'B', updated_at: '2026-12-16T16:42:21Z' },
      ],
      '', [], {},
    );
    // Per-world document element cache: the shared WEB_DOM_STUB fakeDoc caches
    // getElementById nodes forever, retaining every replay's dock/nav DOM.
    const worldEls = {};
    const worldDoc = {
      ...fakeDoc,
      getElementById: (id) => worldEls[id] || (worldEls[id] = Object.assign(new FakeEl('div'), { id })),
    };
    const agentBar = new AgentBar(worldDoc, new FakeEl(), {
      onFocus: () => { feed.applyFilter(); feed.syncRunning(); },
      onSession: () => { feed.applyFilter(); },
    });
    const api = (url, opts = {}) => new Promise((resolve) => {
      const isHistory = String(url).endsWith('/history');
      const isEarlier = String(url).includes('before_turn=');
      const full = isHistory ? !coldWindowPending : true;
      if (isHistory) {
        coldWindowPending = false;
        historyRequests += 1;
      }
      const entry = {
        url: String(url), opts, resolve, done: false, full,
        gen: session ? session.generation : 0,
        finished: serverFinished, forked: serverForked,
        reapproved: serverReapproved, resumed: serverResumed,
        lateSteerD1: serverLateSteerD1, retryD1: serverRetryD1,
        foldD1: serverFoldD1,
        // Stuck retired-epoch server: keeps serving E0 until server_catchup.
        epoch: serverCaughtUp ? 'E1' : 'E0',
        releaseJson: null,
      };
      if (isEarlier) {
        // Headers arrive immediately; body json() streams until 'resolve earlier'.
        const gate = new Promise((r) => { entry.releaseJson = r; });
        resolve({ ok: true, status: 200, json: () => gate });
      }
      fetches.push(entry);
    });
    globalThis.fetch = (url, opts) => api(url, opts);
    const feedRoot = new FakeEl('main');
    const feed = new FeedView(worldDoc, feedRoot, {
      bootStarters: () => [], onUserPrompt: () => {}, onRunning: () => {},
      onApproval: () => {}, onSettled: () => {},
      activeAgent: () => agentBar.focus,
      activeSession: () => agentBar.activeSessionId(),
      currentThread: () => (nav ? nav.curThread : 'web:A'),
      api,
      onSwitchSpecialist: (sp) => agentBar.switchTo(sp),
    });
    feed.reset();
    const promptNav = new PromptNavigator(
      worldDoc, feed.feedEl, new FakeEl('aside'), {},
    );
    feed.hooks.onPromptIndex = () => promptNav.sync(feed);
    // Match real browser DOM: querySelectorAll returns a NodeList (no .some/.map).
    const elProto = Object.getPrototypeOf(feed.feedEl);
    if (!elProto.__nodeListPatched) {
      elProto.__nodeListPatched = true;
      const origQsa = elProto.querySelectorAll;
      elProto.querySelectorAll = function (sel) {
        const arr = origQsa.call(this, sel);
        const nl = {
          length: arr.length,
          item: (i) => arr[i] || null,
          forEach: (fn, thisArg) => arr.forEach(fn, thisArg),
          [Symbol.iterator]: () => arr[Symbol.iterator](),
        };
        arr.forEach((el, i) => { nl[i] = el; });
        return nl;
      };
    }
    let resetCalls = 0;
    let resetsBefore = 0;
    let resetOnResolve = false;
    let domReadyAtStep = false;
    const origReset = feed.reset.bind(feed);
    feed.reset = (...args) => { resetCalls += 1; return origReset(...args); };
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
      doc: worldDoc, model,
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
      const domReadyBefore = feed.domReady;
      const readingBefore = userReading && feed.domReady;
      resetsBefore = resetCalls;
      resetOnResolve = type === 'resolve';
      domReadyAtStep = Boolean(feed.domReady);
      const timerBefore = session.reconnectTimer;
      const resetViewOracle = () => {
        reapproveServed = false;
        resumeServed = false;
        uInHistory = false;
        u2ApprovalExpected = false;
        uTerminalServed = false;
        u2ClearedServed = false;
        d1DoneServed = false;
        d2ForkServed = false;
        d1SettledLive = false;
        d2LiveSeq = 0;
        u2DecidedLive = false;
        u2LiveApprovalSeq = -1;
        u2LiveDecisionSeen = false;
        paginationReachedStart = false;
        u0Rendered = false;
        d2OverlapSent = false;
        d2Step3OkSent = false;
        d1FoldServed = false;
        d1ReconciledLate = false;
        retryD1Served = false;
        lateSteerD1Served = false;
      };
      const sendLive = (seq, ev) => {
        serverHeadSeq = Math.max(serverHeadSeq, seq);
        if (session.source) {
          const es = esList.filter((e) => !e.closed).at(-1);
          if (!es || !es.onmessage || seq <= session.lastSeq) return false;
          es.onmessage({ data: JSON.stringify(ev) });
          return true;
        }
        // In-flight reload (session.open closed thread SSE until /history):
        // live event arrives on the concurrent stream and bumps view watermark.
        const tk = ev.thread_key || 'web:A';
        threadStore.applySseEvent(tk, ev);
        feed.applyEvent(ev);
        return true;
      };
      if (type === 'open' || type === 'switch_back' || type === 'switch_other') {
        userReading = false;
        u0Rendered = false;
        resetViewOracle();
        const target = type === 'switch_other' ? 'web:B' : 'web:A';
        coldWindowPending = target === 'web:A';
        void nav.open(target);
        explicitGen = session.generation;
        seqFloor = 0;
      } else if (type === 'read') {
        if (feed.domReady) {
          feed.scroller.unpin();
          userReading = true;
        }
      } else if (type === 'server_catchup') {
        serverCaughtUp = true;
      } else if (type === 'server_finish') {
        serverFinished = true;
      } else if (type === 'server_fork') {
        serverForked = true;
      } else if (type === 'server_reapprove') {
        serverReapproved = true;
      } else if (type === 'server_resume_u2') {
        serverResumed = true;
      } else if (type === 'server_late_steer_d1') {
        serverLateSteerD1 = true;
        lateSteerSeq = Math.max(
          522, d1LiveSeq + 1, serverHeadSeq + 1,
          (Number(feed.turns.get('D1')?.lastSeq) || 0) + 1,
        );
        serverHeadSeq = lateSteerSeq;
      } else if (type === 'server_retry_d1') {
        serverRetryD1 = true;
        serverHeadSeq = Math.max(serverHeadSeq, 570);
      } else if (type === 'server_fold_d1') {
        serverFoldD1 = true;
        serverHeadSeq = Math.max(serverHeadSeq, 572);
      } else if (type === 'reconcile_late_d1') {
        d1ReconciledLate = true;
        const lateSeq = (Number(feed.turns.get('D1')?.lastSeq) || 520) + 1;
        feed.reconcileHistory({
          latest_seq: lateSeq,
          turns: [{ task_id: 'D1', session_id: 'S_tt', specialist: 'top_talent', kind: 'dispatch', status: 'done', prompt: 'task top_talent', first_seq: 30, last_seq: lateSeq }],
          events: [{ seq: lateSeq, thread_key: 'web:A', task_id: 'D1', session_id: 'S_tt', specialist: 'top_talent', kind: 'state_sync', payload: { state: 'steered', text: 'reconciled steer' } }],
        }, {});
      } else if (type === 'sse_overlap_d2') {
        d2OverlapSent = true;
        const base = (Number(feed.turns.get('D2')?.lastSeq) || 546) + 1;
        feed.applyEvent({
          seq: base, thread_key: 'web:A', task_id: 'D2', session_id: 'S_ev',
          specialist: 'eval', kind: 'text_delta',
          payload: { step: 2, delta: ' next step!', first_seq: base - 2 },
        });
      } else if (type === 'sse_step3_ok_d2') {
        d2Step3OkSent = true;
        const base = (Number(feed.turns.get('D2')?.lastSeq) || 546) + 1;
        feed.applyEvent({
          seq: base, thread_key: 'web:A', task_id: 'D2', session_id: 'S_ev',
          specialist: 'eval', kind: 'step', payload: { step: 3, attempt: 1, status: 'running' },
        });
        feed.applyEvent({
          seq: base + 1, thread_key: 'web:A', task_id: 'D2', session_id: 'S_ev',
          specialist: 'eval', kind: 'text_delta',
          payload: { step: 3, attempt: 1, delta: 'next', first_seq: base - 1 },
        });
      } else if (type === 'epoch_per_turn_rewind') {
        perTurnRewindDone = true;
        clientEpoch = 'E2';
        resetViewOracle();
        userReading = false;
        session.noteSeq(600);
        threadStore.adoptEpoch('E2');
        const p = session.openHistory(session._ctx, true);
        const f = fetches.filter((x) => !x.done && x.url.endsWith('/history')).at(-1);
        if (f) {
          f.done = true;
          f.resolve({ ok: true, status: 200, json: async () => ({
            epoch: 'E2', latest_seq: 601,
            turns: [{ task_id: 'U', session_id: 'S_main', specialist: 'main', kind: 'ingress', status: 'done', prompt: 'hi from user', created_at: '2026-12-16T16:39:31Z', first_seq: 290, last_seq: 300 }],
            events: [],
          }) });
        }
        await p;
      } else if (type === 'sse_replay_d2_err') {
        d2ErrReplayed = true;
        feed.applyEvent({
          seq: 544, thread_key: 'web:A', task_id: 'D2', session_id: 'S_ev',
          specialist: 'eval', kind: 'error', payload: { error: 'd2 failed' },
        });
      } else if (type === 'http_503') {
        const idx = pendingByKind('history');
        if (idx < 0) return;
        const f = fetches[idx];
        f.done = true;
        f.resolve({ ok: false, status: 503, json: async () => ({}) });
      } else if (type === 'sse_error') {
        const es = esList.filter((e) => !e.closed).at(-1);
        if (!es || !es.onerror) return;
        const staleBefore = Boolean(
          feed.historyMeta?.epoch && threadStore.epoch
          && feed.historyMeta.epoch !== threadStore.epoch,
        );
        const wasExhausted = staleBefore && session.retryFailures > 5;
        es.onerror();
        sseErrors += 1;
        if (wasExhausted) {
          // Recovery window: once serverCaughtUp, this reconnect cycle must
          // eventually clear histStale (otherwise revalidation is stuck).
          stuckAfterRecoverySse = serverCaughtUp;
        }
        if (timerBefore !== null && session.reconnectTimer !== timerBefore) {
          sseCancelledTimer = true;
        }
      } else if (type === 'reload' || type === 'tail_refresh') {
        if (type === 'reload') uInHistory = false;
        coldWindowPending = type === 'tail_refresh';
        threadStore.noteLifecycle('web:A', 200);
        void nav.reloadCurrent();
        explicitGen = session.generation;
        seqFloor = 0;
      } else if (type === 'load_earlier') {
        const oldest = feed.oldestTurnId();
        if (oldest) void nav.loadEarlier(oldest);
      } else if (type === 'global_sse') {
        // Sidebar/global stream can carry a newer per-thread cursor than a
        // lagging /history snapshot without any server log rewind.
        threadStore.noteLifecycle('web:A', 600);
      } else if (type === 'global_epoch') {
        // Background poll adopts post-restart E1 and latches U terminal, while
        // the server keeps serving retired E0 /history snapshots (worst case).
        clientEpoch = 'E1';
        threadStore.applyGlobalSnapshot({
          epoch: 'E1', cursor: 600,
          tasks: [{ thread_key: 'web:A', task_id: 'U', specialist: 'main', status: 'done' }],
        });
      } else if (type === 'live_u') {
        const seq = 502;
        sendLive(
          seq,
          arg === 'step'
            ? { seq, thread_key: 'web:A', task_id: 'U', session_id: 'S_main', specialist: 'main', kind: 'step', created_at: '2026-12-16T16:39:32Z', payload: { step: 1, status: 'running' } }
            : { seq, thread_key: 'web:A', task_id: 'U', session_id: 'S_main', specialist: 'main', kind: 'text_delta', created_at: '2026-12-16T16:39:35Z', payload: { step: 1, delta: 'Hello' } },
        );
      } else if (type === 'live_decision') {
        if (sendLive(534, {
          seq: 534, thread_key: 'web:A', task_id: 'U2', session_id: 'S_main',
          specialist: 'main', kind: 'need_decision', created_at: '2026-12-16T16:39:46Z',
          payload: { approval_id: 'AP2', text: 'continue?' },
        })) {
          if (!feed.turns.get('U2')?.isHistorical) {
            u2ApprovalExpected = true;
            u2LiveApprovalSeq = feed.approvalSeq;
            u2LiveDecisionSeen = true;
          }
        }
      } else if (type === 'live_steer_u2') {
        // User sends an optimistic steer; the live echo is missed (offline), so
        // view.lastSeq stays behind 532 until a snapshot backfills it.
        feed.appendUserMessage('steer note', 'U2', { isSteer: true, specialist: 'main', sessionId: 'S_main' });
        userReading = false;
        u2Steered = true;
        u2ApprovalExpected = false;
        serverHeadSeq = Math.max(serverHeadSeq, 537);
      } else if (type === 'decide_u2') {
        if (sendLive(535, {
          seq: 535, thread_key: 'web:A', task_id: 'U2', session_id: 'S_main',
          specialist: 'main', kind: 'state_sync', created_at: '2026-12-16T16:42:21Z',
          payload: { state: 'decided', decision: 'approve' },
        })) {
          u2DecidedLive = true;
          u2ApprovalExpected = false;
        }
      } else if (type === 'live_u2') {
        sendLive(531, {
          seq: 531, thread_key: 'web:A', task_id: 'U2', session_id: 'S_main',
          specialist: 'main', kind: 'step', created_at: '2026-12-16T16:39:45Z',
          payload: { step: 1, status: 'running' },
        });
      } else if (type === 'live_final_d1') {
        const seq = Math.max(520, session.lastSeq + 1);
        if (sendLive(seq, {
          seq, thread_key: 'web:A', task_id: 'D1', session_id: 'S_tt',
          specialist: 'top_talent', kind: 'final', created_at: '2026-12-16T16:43:00Z',
          payload: { text: 'd1 live final' },
        })) {
          d1SettledLive = true;
          d1LiveSeq = seq;
        }
      } else if (type === 'live_d2') {
        if (sendLive(561, {
          seq: 561, thread_key: 'web:A', task_id: 'D2', session_id: 'S_ev',
          specialist: 'eval', kind: 'step', created_at: '2026-12-16T16:43:01Z',
          payload: { step: 2, status: 'running' },
        })) {
          d2LiveSeq = 561;
        }
      } else if (type === 'timer') {
        const id = session.reconnectTimer;
        const t = id !== null ? timers.get(id) : null;
        if (!t) return;
        timers.delete(id);
        t.fn();
      } else if (type === 'resolve') {
        const idx = pendingByKind(arg);
        if (idx < 0) return;
        const f = fetches[idx];
        f.done = true;
        if (arg === 'history') {
          const isB = f.url.includes('/web%3AB/') || f.url.includes('/web:B/');
          const wasDomReady = feed.domReady;
          const d = isB
            ? { ...threadData(true), turns: [{ ...threadData(true).turns[0], task_id: 'B_U', prompt: 'b question', first_seq: 5, last_seq: 10 }], events: [], latest_seq: 10, has_more_turns: false }
            : threadData(f.full, {
              finished: f.finished, forked: f.forked,
              reapproved: f.reapproved, resumed: f.resumed,
              steered: u2Steered, headSeq: serverHeadSeq,
              lateSteerD1: f.lateSteerD1 && !f.finished,
              lateSteerSeq,
              retryD1: f.retryD1 && !f.finished,
              foldD1: f.foldD1 && !f.finished && !f.forked,
            });
          if (!isB && !f.full && d1SettledLive) {
            d.latest_seq = Math.max(d.latest_seq, 520);
          }
          if (!isB && !f.full && f.foldD1 && !f.finished) {
            // Ancient active D1 pinned ahead of the settled tail window [D2].
            d.turns[0] = { ...d.turns[0], created_at: '2026-12-16T10:00:00Z', first_seq: 5 };
            d.turns[1] = { ...d.turns[1], status: 'done', completed_at: '2026-12-16T16:41:39Z' };
          }
          d.epoch = f.epoch || clientEpoch;
          if (d.epoch === 'E0') serverHeadSeq = Math.max(serverHeadSeq, d.latest_seq);
          f.resolve({ ok: true, status: 200, json: async () => d });
          for (let k = 0; k < 3; k++) await Promise.resolve();
          if (!isB && f.gen === session.generation) {
            if (!f.full && !feed.turns.has('U')) {
              reapproveServed = false;
              resumeServed = false;
              uInHistory = false;
              u2ApprovalExpected = false;
              uTerminalServed = false;
              u2ClearedServed = false;
              d1DoneServed = false;
              d2ForkServed = false;
              paginationReachedStart = false;
            }
            if (f.full) {
              uInHistory = true;
              if (!f.forked && feed.turns.has('U0')) u0Rendered = true;
              if (f.foldD1 && !f.finished && !f.forked) d1FoldServed = true;
              if (!f.forked && !f.finished && !f.retryD1 && feed.turns.has('D2')) d2DeltasServed = true;
              if (f.lateSteerD1 && !f.finished && feed.turns.has('D1')) lateSteerD1Served = true;
              if (f.retryD1 && !f.finished && feed.turns.has('D1')) retryD1Served = true;
              if (f.reapproved) reapproveServed = true;
              if (f.resumed) resumeServed = true;
              u2ApprovalExpected = !f.finished && !f.resumed && !u2DecidedLive && !u2Steered;
              if (f.finished) {
                uTerminalServed = true;
                u2ClearedServed = true;
                if (!d1SettledLive || d1LiveSeq < 551) d1DoneServed = true;
              }
              if (f.forked && d.epoch === threadStore.epoch && d2LiveSeq < d.latest_seq) {
                d2ForkServed = true;
              }
            }
            if (session.generation === explicitGen) {
              const appliedCursor = Math.max(
                session.lastSeq,
                Number(feed.historyMeta?.latestSeq) || 0,
              );
              seqFloor = Math.max(seqFloor, Math.min(d.latest_seq, appliedCursor));
              seqFloorGen = session.generation;
            }
          }
        } else if (arg === 'earlier') {
          const onA = nav.curThread === 'web:A';
          const uBefore = feed.turns.get('U');
          const u2Before = feed.turns.get('U2');
          const uWasShell = !uBefore || !uBefore.userInputs.some((i) => !i.isSteer);
          const u2WasShell = !u2Before || !u2Before.userInputs.some((i) => !i.isSteer);
          const d = threadData(true, { finished: serverFinished, forked: false, steered: u2Steered, headSeq: serverHeadSeq });
          serverHeadSeq = Math.max(serverHeadSeq, d.latest_seq);
          const staleD1 = { ...d.turns.find((t) => t.task_id === 'D1'), status: 'running', report_status: '', last_seq: 35 };
          const u2Earlier = serverFinished
            ? d.turns[1]
            : { ...d.turns[1], status: 'running', last_seq: 531 };
          f.done = true;
          f.releaseJson({
            ...d,
            latest_seq: Number(feed.historyMeta?.latestSeq) || 0,
            turns: [d.turns[0], u2Earlier, staleD1],
            events: d.events.filter((e) => e.task_id === 'U' || e.task_id === 'U2'),
            has_more_turns: false,
          });
          for (let k = 0; k < 3; k++) await Promise.resolve();
          if (onA && feed.turns.has('U')) {
            uInHistory = true;
            paginationReachedStart = true;
            if (serverFinished && uWasShell) {
              uTerminalServed = true;
            }
            if (serverFinished && u2WasShell) {
              u2ApprovalExpected = false;
              u2ClearedServed = true;
            }
          }
        } else if (arg === 'agents') {
          const d = threadData(true);
          f.resolve({
            ok: true, status: 200,
            json: async () => ({ epoch: clientEpoch, activity_seq: 100, agents: d.agents, focus_specialist: 'main' }),
          });
        } else {
          f.resolve({ ok: true, status: 200, json: async () => ({ epoch: clientEpoch, threads: [] }) });
        }
      } else if (type === 'switch') {
        if (agentBar.buttons.has(arg)) void agentBar.switchTo(arg);
      } else if (type === 'raf') {
        const list = [...rafs.values()];
        rafs.clear();
        for (const fn of list) fn();
      }
      for (let k = 0; k < 3; k++) await Promise.resolve();
      if (type !== 'open' && type !== 'switch_other' && type !== 'switch_back') {
        if (domReadyBefore && !feed.domReady && !readingViolation) {
          readingViolation = 'I7_dom_ready_lost';
        } else if (readingBefore && userReading && feed.scroller.pinned && !readingViolation) {
          readingViolation = 'I7_reading_reset_to_pinned';
        }
      }
    }

    function observe() {
      const u = feed.turns.get('U');
      const u2 = feed.turns.get('U2');
      const u2Prompts = u2 ? u2.userInputs.filter((i) => !i.isSteer).length : 0;
      const u2Approval = u2?.approval?.id || '';
      const hasPrompt = Boolean(
        u && u.userInputs.some((i) => (i.source?.role || 'user') === 'user'),
      );
      const vis = Boolean(u && feed.isTurnVisible(u));
      const inNav = promptNav.items.some((e) => e.view.key === 'U');
      const cnt = promptNav.count.textContent;
      const peers = promptNav.peerItems.length;
      const pendH = pendingByKind('history') >= 0;
      const pendE = pendingByKind('earlier') >= 0;
      const quiescent =
        !pendH && !pendE && pendingByKind('agents') < 0
        && rafs.size === 0 && session.reconnectTimer === null;
      const epochRegressed =
        threadStore.retiredEpochs.has(clientEpoch)
        || threadStore.retiredEpochs.has(threadStore.epoch);
      const settled = Boolean(
        u && u.terminal && u.composeText().includes('final answer from main')
        && !feed.activeTasks.has('U'),
      );
      const histStale = Boolean(
        feed.historyMeta?.epoch && threadStore.epoch
        && feed.historyMeta.epoch !== threadStore.epoch,
      );
      const d1 = feed.turns.get('D1');
      const onB = nav.curThread === 'web:B';
      let violation = null;
      if (session.generation !== explicitGen || historyRequests > 9 + 6 * sseErrors) {
        violation = 'I4_revalidation_unbounded_or_reset';
      } else if (
        session.generation === seqFloorGen
        && Math.max(session.lastSeq, Number(feed.historyMeta?.latestSeq) || 0) < seqFloor
      ) {
        violation = 'I5_cursor_regressed';
      } else if (epochRegressed) {
        violation = 'I3_epoch_regressed';
      } else if (onB && (u || u2 || d1 || feed.turns.has('D2'))) {
        violation = 'I15_cross_thread_contaminated';
      } else if (!onB && uInHistory && !hasPrompt) {
        violation = 'I1_prompt_lost';
      } else if (!onB && uTerminalServed && !settled) {
        violation = 'I6_shell_not_settled';
      } else if (readingViolation) {
        violation = readingViolation;
      } else if (sseCancelledTimer) {
        violation = 'I9_revalidation_cancelled_by_sse_error';
      } else if (!onB && uInHistory && u2Prompts !== (resumeServed ? 2 : 1)) {
        violation = 'I8_approval_turn_prompt_duplicated_or_lost';
      } else if (!onB && u2ApprovalExpected && u2Approval !== 'AP2') {
        violation = 'I8_shell_approval_missing';
      } else if (
        !onB && (
          (uTerminalServed && (!u?.terminal || feed.activeTasks.has('U')))
          || (
            u2ClearedServed
            && (u2Approval || (!u2?.terminal && !(resumeServed && !serverFinished)) || feed.waitingTasks.has('U2'))
          )
          || (d1DoneServed && (d1?.dispatchCard?.state?.status !== 'done' || feed.activeTasks.has('D1')))
        )
      ) {
        violation = 'I10_open_turn_converges';
      } else if (!onB && d1SettledLive && !retryD1Served && feed.activeTasks.has('D1')) {
        violation = 'I11_zombie_active_after_earlier';
      } else if (
        histStale && session.retryFailures >= 1 && session.retryFailures <= 5
        && !pendH && session.reconnectTimer === null
      ) {
        violation = 'I12_revalidation_stalled';
      } else if (!onB && d2ForkServed && d2LiveSeq < 560 && feed.turns.has('D2')) {
        violation = 'I13_ghost_turn_retained';
      } else if (
        !onB && u2DecidedLive && !u2ClearedServed && !resumeServed
        && (u2Approval || feed.waitingTasks.has('U2'))
      ) {
        violation = 'I14_approval_resurrected_after_decide';
      } else if (
        !onB && u2LiveDecisionSeen && !reapproveServed && u2Approval === 'AP2'
        && feed.approvalSeq !== u2LiveApprovalSeq
      ) {
        violation = 'I16_approval_seq_bumped_on_replay';
      } else if (!onB && paginationReachedStart && Boolean(feed.loadMoreBtn)) {
        violation = 'I17_pagination_clobbered_by_tail_refresh';
      } else if (
        !onB && reapproveServed && !serverFinished
        && u2?.approval?.text !== 'second approval?'
      ) {
        violation = 'I18_second_approval_converges';
      } else if (
        !onB && resumeServed && (() => {
          const u3 = feed.turns.get('U3');
          if (!u3 || u3 !== u2) return true;
          const decLines = u3.userInputs.filter((i) => i.text.startsWith('[Decision')).length;
          if (decLines !== 1) return true;
          if (!uTerminalServed && u3.approval?.id !== 'AP3') return true;
          return uTerminalServed ? !u3.terminal : Boolean(u3.terminal);
        })()
      ) {
        violation = 'I19_folded_resume_converges';
      } else if (
        !onB && (() => {
          for (const v of new Set(feed.turns.values())) {
            if ((v.root.querySelectorAll?.('.err-box') || []).length > 1) return true;
          }
          const uText = u ? u.composeText() : '';
          const helloCount = uText ? uText.split('Hello').length - 1 : 0;
          const thinkCount = uText ? uText.split('thinking').length - 1 : 0;
          const steerCount = u2 ? u2.userInputs.filter((i) => i.isSteer && i.text === 'steer note').length : 0;
          return helloCount > 1 || thinkCount > 1 || steerCount > 1;
        })()
      ) {
        violation = 'I20_idempotent_replay';
      } else if (!onB && [...feed.waitingTasks].some((tid) => feed.activeTasks.has(tid))) {
        violation = 'I21_waiting_and_active_overlap';
      } else if (!onB && domReadyAtStep && resetOnResolve && resetCalls > resetsBefore) {
        violation = 'I22_snapshot_forced_view_reset';
      } else if (
        !onB && lateSteerD1Served && !retryD1Served
        && !d1?.userInputs?.some((i) => i.isSteer && i.text === 'd1 late steer')
      ) {
        violation = 'I23_late_terminal_steer_kept';
      } else if (
        !onB && retryD1Served
        && (Boolean(d1?.terminal) || !(d1?.composeText() || '').includes('retry tail'))
      ) {
        violation = 'I24_inplace_retry_reopened';
      } else if (
        !onB && reapproveServed && !serverFinished && (() => {
          const txt = u?.composeText() || '';
          return !txt.includes('More work') || txt.split('Hello').length - 1 > 1;
        })()
      ) {
        violation = 'I25_sealed_delta_aligned';
      } else if (
        !onB && d2DeltasServed && !serverFinished && !serverForked && !retryD1Served
        && (feed.turns.get('D2')?.userInputs?.length || 0) > 0
        && !(feed.turns.get('D2').composeText() || '').includes('OK\n\nOK, next')
      ) {
        violation = 'I26_cross_step_prefix_preserved';
      } else if (
        !onB && agentBar.focus === 'eval' && feed.turns.has('C1')
        && feed.isTurnVisible(feed.turns.get('C1'))
        && !promptNav.peerItems.some((it) => String(it.input.text).includes('consult prompt'))
      ) {
        violation = 'I27_consult_peer_indexed';
      } else if (!onB && u0Rendered && !serverForked && !perTurnRewindDone && !feed.turns.has('U0')) {
        violation = 'I28_same_second_page_kept';
      } else if (
        !onB && d1FoldServed && agentBar.focus === 'main' && feed.turns.has('D1')
        && feed.isTurnVisible(feed.turns.get('D1'))
        && !promptNav.peerItems.some((it) => String(it.input.text).includes('task top_talent'))
      ) {
        violation = 'I29_dispatch_peer_nav_kept';
      } else if (
        !onB && d1ReconciledLate && !serverRetryD1
        && !d1?.userInputs?.some((i) => i.isSteer && i.text === 'reconciled steer')
      ) {
        violation = 'I30_reconcile_terminal_late_events';
      } else if (
        !onB && d2Step3OkSent && feed.turns.has('D2')
        && !(feed.turns.get('D2').composeText() || '').endsWith('OK, next\n\nnext')
      ) {
        violation = 'I36_repeated_step_text_kept';
      } else if (
        !onB && d2OverlapSent && !reapproveServed && (feed.turns.get('D2')?._rawText || '')
        && (() => {
          const txt = feed.turns.get('D2').composeText() || '';
          return txt.includes(' next next') || !txt.endsWith('OK, next step!');
        })()
      ) {
        violation = 'I33_partial_sse_overlap_dedup';
      } else if (
        !onB && d1FoldServed && feed.turns.has('D4')
        && (feed.turns.get('D4') === feed.turns.get('D1') || feed.turns.get('D4') === feed.turns.get('U'))
      ) {
        violation = 'I34_orphan_decision_not_folded';
      } else if (
        !onB && perTurnRewindDone && (Number(feed.turns.get('U')?.lastSeq) || 0) !== 300
      ) {
        violation = 'I35_per_turn_epoch_rewind_resets';
      } else if (
        PROFILE === 'extended' && !onB && reapproveServed && !serverFinished && !d2OverlapSent && !serverRetryD1
        && !serverForked && feed.turns.has('D2')
        && (() => {
          const txt = feed.turns.get('D2').composeText() || '';
          return txt.includes('neOK') || !txt.includes('OK\n\nOK, next done');
        })()
      ) {
        violation = 'I31_multistep_first_seq_aligned';
      } else if (
        !onB && quiescent && uInHistory && agentBar.focus === 'main' && !d1ReconciledLate
        && (!vis || !inNav || cnt !== String(
          2 + (feed.turns.has('U0') ? 1 : 0) + (resumeServed ? 1 : 0)
          + (u2?.userInputs.some((i) => i.isSteer) ? 1 : 0),
        ))
      ) {
        violation = 'I2_rail_inconsistent';
      }
      return {
        violation,
        detail: {
          uInHistory, hasPrompt, vis, inNav, cnt, peers, settled,
          focus: agentBar.focus,
          epoch: threadStore.epoch,
          historyRequests,
          generation: session.generation,
          lastSeq: session.lastSeq,
          retryFailures: session.retryFailures,
          uState: !u ? 'absent' : (hasPrompt ? 'hydrated' : 'shell'),
        },
      };
    }

    function sig() {
      const obs = observe().detail;
      const u = feed.turns.get('U');
      const u2 = feed.turns.get('U2');
      const u2State = !u2
        ? 'absent'
        : (u2.approval ? 'approval' : (u2.userInputs.length ? 'prompt' : 'shell'));
      const pend = ['history', 'earlier', 'agents', 'threads']
        .map((k) => (pendingByKind(k) >= 0 ? k[0] : '-')).join('');
      const d1Status = feed.turns.get('D1')?.dispatchCard?.state?.status || '-';
      const timerStack = session.reconnectTimer !== null
        ? (timers.get(session.reconnectTimer)?.stack || '')
        : '';
      // Distinguish SSE-reconnect timers from history-revalidation timers:
      // they hold different retry intents even at identical retryFailures.
      const timerKind = !timerStack
        ? '-'
        : (timerStack.includes('scheduleReconnect') ? 'sse' : 'hist');
      // Quotient projection: derived nav projections (cnt/peers/inNav/vis) are
      // checked as invariants in observe() (violating states are terminal and
      // never merged), so they need not split non-violating bisimilar states.
      // Mutually exclusive D1 scenario booleans collapse into one phase enum.
      const d1Phase = serverRetryD1
        ? (retryD1Served ? 8 : 7)
        : serverLateSteerD1
          ? (lateSteerD1Served ? 6 : 5)
          : serverFoldD1
            ? (d1FoldServed ? 4 : 3)
            : d1DoneServed
              ? 2
              : d1SettledLive
                ? 1
                : 0;
      const pendingHist = fetches.find((f) => !f.done && f.url.endsWith('/history'));
      const histVariant = !pendingHist
        ? 0
        : pendingHist.retryD1
          ? 4
          : pendingHist.foldD1
            ? 3
            : pendingHist.lateSteerD1
              ? 2
              : 1;
      return JSON.stringify([
        nav.curThread,
        histVariant,
        obs.uInHistory ? 1 : 0, obs.uState, obs.settled ? 1 : 0, obs.focus,
        pend, Boolean(feed.inner && feed.turns.size), rafs.size > 0 ? 1 : 0,
        u && u.isHistorical ? 1 : 0,
        u2State, u2 ? u2.userInputs.length : 0,
        u2DecidedLive ? 1 : 0, paginationReachedStart ? 1 : 0,
        feed.domReady ? 1 : 0, feed.scroller.pinned ? 1 : 0,
        serverCaughtUp ? 1 : 0, serverFinished ? 1 : 0, serverForked ? 1 : 0,
        serverReapproved ? 1 : 0, serverResumed ? 1 : 0,
        reapproveServed ? 1 : 0, resumeServed ? 1 : 0,
        d1Phase, d1Status, feed.turns.has('D2') ? 1 : 0,
        feed.activeTasks.size > 0 ? 1 : 0,
        feed.historyMeta?.epoch || '-',
        threadStore.epoch, threadStore.threadStamp('web:A') > 0 ? 1 : 0,
        threadStore.threadSeq('web:A') > serverHeadSeq
          ? 2
          : (threadStore.threadSeq('web:A') > 0 ? 1 : 0),
        serverHeadSeq > 45 ? 1 : 0, u2Steered ? 1 : 0,
        d2ErrReplayed ? 1 : 0, feed.turns.has('U0') ? 1 : 0,
        d1ReconciledLate ? 1 : 0,
        d2OverlapSent ? 1 : 0, perTurnRewindDone ? 1 : 0,
        d2Step3OkSent ? 1 : 0,
        timerKind, Math.min(session.retryFailures, 6),
        Math.min(historyRequests, 2),
      ]);
    }

    function actions() {
      const acts = [];
      // epoch_per_turn_rewind is a terminal DB-swap probe; stop expanding after it.
      if (perTurnRewindDone) return acts;
      const onA = nav.curThread === 'web:A';
      const esLive = esList.some((e) => !e.closed);
      const pendH = pendingByKind('history') >= 0;
      if (!pendH) acts.push(['open'], ['reload']);
      if (!pendH && onA && (paginationReachedStart || u0Rendered)) acts.push(['tail_refresh']);
      // Cross-thread hazard: switching away while loadEarlier body is in flight.
      if (onA && pendingByKind('earlier') >= 0) acts.push(['switch_other']);
      if (!pendH && !onA) acts.push(['switch_back']);
      if (pendH) acts.push(['resolve', 'history']);
      if (PROFILE !== 'extended' && pendH && clientEpoch === 'E1' && historyRequests > 1) acts.push(['http_503']);
      if (pendingByKind('earlier') >= 0) acts.push(['resolve', 'earlier']);
      if (pendingByKind('agents') >= 0) acts.push(['resolve', 'agents']);
      if (pendingByKind('threads') >= 0) acts.push(['resolve', 'threads']);
      if (session.reconnectTimer !== null) acts.push(['timer']);
      if (feed.domReady && feed.scroller.pinned) acts.push(['read']);
      if (esLive) acts.push(['sse_error']);
      if (onA && esLive && !pendH) {
        if (!serverFinished && !uTerminalServed) acts.push(['live_u', 'delta'], ['live_u', 'step']);
        if (!serverFinished && !uInHistory && !u2ClearedServed && !u2DecidedLive && !u2Steered) {
          acts.push(['live_decision']);
          if (!uInHistory && feed.scroller.pinned) acts.push(['live_steer_u2']);
        }
      }
      if (
        onA && esLive && pendH && !u2ClearedServed && !u2DecidedLive
        && !serverReapproved
        && feed.turns.get('U2')?.approval?.id === 'AP2'
      ) {
        acts.push(['decide_u2']);
      }
      if (onA && esLive && !pendH) {
        if (!uInHistory) acts.push(['live_u2']);
        if (!d1SettledLive && !d1DoneServed) acts.push(['live_final_d1']);
      }
      if (PROFILE === 'extended') {
        if (onA && uInHistory && threadStore.epoch === 'E0' && !perTurnRewindDone) {
          acts.push(['epoch_per_turn_rewind']);
        }
        if (onA && d2DeltasServed && !serverReapproved && !serverFinished && !d2OverlapSent && !d2Step3OkSent && (feed.turns.get('D2')?.composeText() || '').endsWith('OK, next')) {
          acts.push(['sse_overlap_d2']);
        }
        if (onA && d2DeltasServed && !serverReapproved && !serverFinished && !d2OverlapSent && !d2Step3OkSent && (feed.turns.get('D2')?.composeText() || '').endsWith('OK, next')) {
          acts.push(['sse_step3_ok_d2']);
        }
        if (onA && uTerminalServed && !serverForked && !d2ErrReplayed) {
          acts.push(['sse_replay_d2_err']);
        }
        if (
          onA && d1SettledLive && !serverFinished && !serverLateSteerD1
          && !serverRetryD1 && !serverFoldD1 && !d1DoneServed
        ) {
          acts.push(['server_fold_d1'], ['reconcile_late_d1']);
        }
        if (
          onA && d1SettledLive && !serverFinished && !serverLateSteerD1
          && !serverRetryD1 && !d1DoneServed
        ) {
          acts.push(['server_late_steer_d1'], ['server_retry_d1']);
        }
      }
      if (onA && esLive && pendH && serverForked && !d2LiveSeq) {
        acts.push(['live_d2']);
      }
      if (
        onA && esLive && pendingByKind('earlier') < 0
        && !paginationReachedStart
        && ((!d1SettledLive && !d1DoneServed) || (!uInHistory && serverFinished))
      ) {
        acts.push(['load_earlier']);
      }
      if (!pendH && !serverFinished) acts.push(['server_finish']);
      if (PROFILE !== 'extended' && uInHistory && !pendH && !serverForked) acts.push(['server_fork']);
      if (onA && !pendH && !serverFinished && !serverReapproved && !serverResumed && !d2OverlapSent && !d2Step3OkSent && feed.turns.get('U2')?.approval) {
        acts.push(['server_reapprove']);
      }
      if (onA && !pendH && !serverResumed && !serverReapproved && !d2Step3OkSent && !d2OverlapSent && feed.turns.get('U2')?.approval) {
        acts.push(['server_resume_u2']);
      }
      acts.push(['global_sse']);
      if (PROFILE !== 'extended') {
        if (threadStore.epoch === 'E0') acts.push(['global_epoch']);
        if (threadStore.epoch === 'E1' && !serverCaughtUp) acts.push(['server_catchup']);
      }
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

  let frontier = [{ trace: [], acts: null }];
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
    for (const { trace, acts: cachedActs } of frontier) {
      let acts = cachedActs;
      if (!acts) {
        const w0 = await replay(trace);
        acts = w0.actions();
        w0.cleanup();
      }
      for (const a of acts) {
        const t2 = [...trace, a];
        const w = await replay(t2);
        transitions++;
        const obs = w.observe();
        const sg = w.sig();
        const childActs = obs.violation ? null : w.actions();
        w.cleanup();
        if (obs.violation) {
          violatingStates++;
          if (!firstCE) firstCE = { trace: t2, violation: obs.violation, detail: obs.detail };
          continue;
        }
        if (!seen.has(sg)) {
          seen.add(sg);
          next.push({ trace: t2, acts: childActs });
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


def _run_real_bfs(
    variants: list[tuple[str, str]],
    profile: str = "core",
    depth: int = 6,
) -> list[dict[str, Any]]:
    def run_one(variant: tuple[str, str]) -> dict[str, Any]:
        proc = subprocess.run(
            [
                "node",
                "--input-type=module",
                "-e",
                WEB_DOM_STUB + "\n" + _REAL_BFS_JS,
            ],
            capture_output=True,
            text=True,
            timeout=360,
            env={
                **os.environ,
                "BFS_VARIANTS": json.dumps([variant]),
                "BFS_MAX_DEPTH": str(depth),
                "BFS_PROFILE": profile,
            },
        )
        if proc.returncode != 0:
            # Production must never throw; for mutants, an uncaught exception
            # (e.g. NodeList.some is not a function) is itself the defect.
            assert variant[0] != "production", proc.stderr
            return {
                "label": variant[0],
                "states": 0,
                "nonViolatingStates": 0,
                "transitions": 0,
                "violatingStates": 1,
                "shortestCounterexample": {
                    "trace": [],
                    "violation": "I0_uncaught_exception",
                    "detail": proc.stderr[-400:],
                },
            }
        return cast(dict[str, Any], json.loads(proc.stdout)[0])

    # Each variant is a full Node BFS: 8 parallel workers peaked at ~2.4GB and
    # got OOM-killed under a 2GB sandbox/CI cap. Two at a time keeps the peak
    # under ~1.2GB and the whole formal file inside ~3 minutes.
    with ThreadPoolExecutor(max_workers=min(2, max(1, len(variants)))) as pool:
        return list(pool.map(run_one, variants))


def _copy_static(dst: Path) -> Path:
    target = dst / "static"
    shutil.copytree(_STATIC_DIR, target)
    return target


def _replace_once(path: Path, old: str, new: str) -> None:
    src = path.read_text(encoding="utf-8")
    assert old in src, f"needle missing in {path.name}: {old!r}"
    path.write_text(src.replace(old, new, 1), encoding="utf-8")


def _wave_zero(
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
        "    } finally {\n      this.hooks.onPromptIndex?.();\n    }\n"
        "    this._setupDeferredHydration();\n  }",
        "    } finally {\n    }\n    this._setupDeferredHydration();\n  }",
    )
    # Mutant C: retired-epoch /history snapshot is swallowed without rendering.
    mut_c = _copy_static(tmp_path / "mut_c")
    _replace_once(
        mut_c / "thread_nav.js",
        "        if (merged.dropped) {\n",
        "        if (merged.dropped) {\n          return;\n        }\n        if (merged.dropped) {\n",
    )
    # Mutant D: re-adopting a retired epoch rolls threadStore.epoch backwards.
    mut_d = _copy_static(tmp_path / "mut_d")
    _replace_once(
        mut_d / "thread_nav.js",
        "        if (merged.dropped) {\n",
        "        if (merged.dropped && data?.epoch) {\n"
        "          threadStore.retiredEpochs.delete(data.epoch);\n"
        "          threadStore.mergeHistoryActivity(tk, data, {});\n"
        "        }\n"
        "        if (merged.dropped) {\n",
    )
    # Mutant E: synchronous reloadCurrent() inside onHistory resets the session.
    mut_e = _copy_static(tmp_path / "mut_e")
    _replace_once(
        mut_e / "thread_nav.js",
        "            session.revalidateHistory?.();",
        "            void this.reloadCurrent();",
    )
    # Mutant F: provisional shells never adopt the snapshot's historical lifecycle.
    mut_f = _copy_static(tmp_path / "mut_f")
    _replace_once(
        mut_f / "turns.js",
        "      existing.isHistorical = !(\n        this.backfillOpen\n"
        "        && ACTIVE_STATUSES.has(turn.status)\n"
        "        && !this.isStaleSnapshotTurn(turn)\n      );",
        "      existing.isHistorical = false;",
    )
    # Mutant G: background /history resets the feed (loses domReady, pins scroller).
    mut_g = _copy_static(tmp_path / "mut_g")
    _replace_once(
        mut_g / "thread_nav.js",
        "        if (!rewound && !fromSnapshot && (hasNewerLive || wasDomReady)) {",
        "        if (!rewound && !hasNewerLive && wasDomReady) {\n"
        "          feed.reset();\n"
        "          feed.applyHistory(data.turns || [], data.events || [], { preserveScroll: true });\n"
        "          return;\n"
        "        }\n"
        "        if (hasNewerLive) {",
    )
    # Mutant H: prompt hydration ignores source task_id and trusts promptRendered.
    mut_h = _copy_static(tmp_path / "mut_h")
    _replace_once(
        mut_h / "turns.js",
        "      if (!this.hasRenderedTaskPrompt(view, taskId)) {",
        "      if (!view.promptRendered) {",
    )
    # Mutant I: applyEvent drops unshown need_decision on open backfill.
    mut_i = _copy_static(tmp_path / "mut_i")
    _replace_once(
        mut_i / "turns.js",
        "      const unshownApproval =\n        ev.kind === 'need_decision'\n",
        "      const unshownApproval =\n        ev.kind === '__never__'\n",
    )
    # Mutant J: SSE onerror clears and replaces the pending revalidation timer.
    mut_j = _copy_static(tmp_path / "mut_j")
    _replace_once(
        mut_j / "session.js",
        "    if (this.reconnectTimer !== null) {\n"
        "      // Reuse the in-flight history revalidation/retry timer.\n"
        "      return;\n"
        "    }",
        "    if (this.reconnectTimer !== null) {\n"
        "      clearTimeout(this.reconnectTimer);\n"
        "    }",
    )

    results = _run_real_bfs(
        [
            ("production", STATIC_URI.rstrip("/")),
            ("mutant_A_no_loadHistoryTurn_hydrate", mut_a.as_uri()),
            ("mutant_B_no_finishHistory_notify", mut_b.as_uri()),
            ("mutant_C_swallow_retired_epoch_history", mut_c.as_uri()),
            ("mutant_D_regress_retired_epoch", mut_d.as_uri()),
            ("mutant_E_sync_reload_on_retired_epoch", mut_e.as_uri()),
            ("mutant_F_skip_shell_settle_events", mut_f.as_uri()),
            ("mutant_G_reset_feed_on_background_history", mut_g.as_uri()),
            ("mutant_H_promptRendered_prompt_dedup", mut_h.as_uri()),
            ("mutant_I_drop_shell_need_decision", mut_i.as_uri()),
            ("mutant_J_sse_error_cancels_revalidation", mut_j.as_uri()),
        ]
    )
    by_label = {r["label"]: r for r in results}
    prod = by_label["production"]
    assert prod["states"] > 100
    assert prod["violatingStates"] == 0, prod["shortestCounterexample"]
    _assert_mutants_killed(
        by_label,
        (
            ("mutant_A_no_loadHistoryTurn_hydrate", ("I1_prompt_lost",)),
            ("mutant_B_no_finishHistory_notify", ("I2_rail_inconsistent",)),
            (
                "mutant_C_swallow_retired_epoch_history",
                ("I1_prompt_lost", "I5_cursor_regressed"),
            ),
            ("mutant_D_regress_retired_epoch", ("I3_epoch_regressed",)),
            (
                "mutant_E_sync_reload_on_retired_epoch",
                ("I4_revalidation_unbounded_or_reset",),
            ),
            (
                "mutant_F_skip_shell_settle_events",
                ("I6_shell_not_settled", "I1_prompt_lost"),
            ),
            (
                "mutant_G_reset_feed_on_background_history",
                ("I7_dom_ready_lost", "I7_reading_reset_to_pinned"),
            ),
            (
                "mutant_H_promptRendered_prompt_dedup",
                ("I8_approval_turn_prompt_duplicated_or_lost",),
            ),
            (
                "mutant_I_drop_shell_need_decision",
                (
                    "I8_shell_approval_missing",
                    "I16_approval_seq_bumped_on_replay",
                ),
            ),
            (
                "mutant_J_sse_error_cancels_revalidation",
                ("I9_revalidation_cancelled_by_sse_error",),
            ),
        ),
    )


def _wave_conv(
    tmp_path: Path,
) -> None:
    # Mutant K: open hydrated turns never converge lifecycle from full /history.
    mut_k = _copy_static(tmp_path / "mut_k")
    _replace_once(
        mut_k / "turns.js",
        "    if (\n      !this.backfillOpen\n"
        "      || !viewTurns.some((t) => this._preHistoryKeys?.has(t.task_id))",
        "    if (\n      true\n      || !this.backfillOpen",
    )
    _replace_once(
        mut_k / "turns.js",
        "        this.backfillOpen\n        && ACTIVE_STATUSES.has(turn.status)",
        "        false\n        && ACTIVE_STATUSES.has(turn.status)",
    )
    # Mutant L: loadTurns re-activates turns already settled by live SSE.
    mut_l = _copy_static(tmp_path / "mut_l")
    _replace_once(
        mut_l / "turns.js",
        "        !view\n"
        "        || view.terminal\n"
        "        || (this.historicalOnly && snapSeq > 0 && (view.lastSeq || 0) > snapSeq)",
        "        !view",
    )
    # Mutant M: retry timer ignores stale epoch (SSE error / 503 drops revalidation).
    mut_m = _copy_static(tmp_path / "mut_m")
    _replace_once(
        mut_m / "session.js",
        "        || (kind === 'history-retry' && (this.lastSeq === 0 || this._isHistoryStale(ctx)))\n"
        "        || (this.retryFailures <= MAX_HISTORY_RETRIES && this._isHistoryStale(ctx));",
        "        || (kind === 'history-retry' && this.lastSeq === 0);",
    )
    # Mutant N: forked-away ghost turns are never pruned on full refresh.
    mut_n = _copy_static(tmp_path / "mut_n")
    _replace_once(
        mut_n / "turns.js",
        "  pruneGhostTurns(turns, meta) {\n",
        "  pruneGhostTurns(turns, meta) {\n    return;\n",
    )
    # Mutant O: previously-prompted turns skip unshown need_decision backfill.
    mut_o = _copy_static(tmp_path / "mut_o")
    _replace_once(
        mut_o / "turns.js",
        "        && !unshownApproval",
        "        && !(unshownApproval && existing.userInputs.length === 0)",
    )
    # Mutant P: approval backfill ignores local decide & bumps approvalSeq on replay.
    mut_p = _copy_static(tmp_path / "mut_p")
    _replace_once(
        mut_p / "turns.js",
        "      if (view.terminal || this.hasLocalDecision(view, ev.task_id || view.key)) {\n"
        "        return;\n"
        "      }\n"
        "      if (view.approval?.id === id) {",
        "      if (false) {",
    )
    _replace_once(
        mut_p / "turns.js",
        "        && ev.kind !== 'task_started'\n        && !unshownApproval",
        "        && ev.kind !== 'task_started'\n        && ev.kind !== 'need_decision'",
    )
    _replace_once(
        mut_p / "turns.js",
        "      !TERMINAL.has(turn.status)\n      && (\n        viewTurns.some((t) => this.hasLocalDecision(view, t.task_id))\n",
        "      !TERMINAL.has(turn.status)\n      && (\n        false\n",
    )
    # Mutant S (background tail refresh overwrites the pagination frontier) is
    # no longer reachable from this heavy BFS: a caught-up tail refresh now
    # takes the metadata-only fast path and never calls applyHistory. It is
    # killed deterministically by
    # test_paginated_tail_refresh_keeps_load_more_frontier.
    # Mutant T: loadEarlier skips the post-json() stale thread/feed check.
    mut_t = _copy_static(tmp_path / "mut_t")
    _replace_once(
        mut_t / "thread_nav.js",
        "    if (\n      stale()\n      || (activeEpoch && respEpoch && respEpoch !== activeEpoch)",
        "    if (\n      false\n      || (activeEpoch && respEpoch && respEpoch !== activeEpoch)",
    )
    # Note: Round 2's Mutant U (pre-advancing existing.lastSeq in loadHistoryTurn)
    # is now equivalent by construction: applyHistory snapshots preSeqs before
    # loadTurns runs, and loadTurns' view.lastSeq guard is covered by Mutant Z5.
    # Mutant V: compact [Decision ...] turn skips prompt hydration on fold.
    mut_v = _copy_static(tmp_path / "mut_v")
    _replace_once(
        mut_v / "turns.js",
        "        this.hydrateTurnPrompt(prior, turn);\n        return prior;",
        "        return prior;",
    )

    wave2 = _run_real_bfs(
        [
            ("production", STATIC_URI.rstrip("/")),
            ("mutant_K_no_open_turn_lifecycle_reconcile", mut_k.as_uri()),
            ("mutant_L_loadTurns_reactivates_terminal", mut_l.as_uri()),
            ("mutant_M_retry_timer_ignores_stale_epoch", mut_m.as_uri()),
            ("mutant_N_keep_forked_ghost_turns", mut_n.as_uri()),
            ("mutant_O_steered_turn_skips_approval", mut_o.as_uri()),
            ("mutant_P_decision_replay_not_idempotent", mut_p.as_uri()),
            ("mutant_T_loadEarlier_cross_thread_mix", mut_t.as_uri()),
            ("mutant_V_skip_compact_decision_prompt", mut_v.as_uri()),
        ]
    )
    by_label2 = {r["label"]: r for r in wave2}
    assert by_label2["production"]["violatingStates"] == 0
    _assert_mutants_killed(
        by_label2,
        (
            (
                "mutant_K_no_open_turn_lifecycle_reconcile",
                ("I10_open_turn_converges", "I6_shell_not_settled", "I8_shell_approval_missing"),
            ),
            (
                "mutant_L_loadTurns_reactivates_terminal",
                ("I11_zombie_active_after_earlier", "I21_waiting_and_active_overlap"),
            ),
            (
                "mutant_M_retry_timer_ignores_stale_epoch",
                ("I12_revalidation_stalled",),
            ),
            ("mutant_N_keep_forked_ghost_turns", ("I13_ghost_turn_retained",)),
            (
                "mutant_O_steered_turn_skips_approval",
                ("I8_shell_approval_missing",),
            ),
            (
                "mutant_P_decision_replay_not_idempotent",
                (
                    "I14_approval_resurrected_after_decide",
                    "I16_approval_seq_bumped_on_replay",
                ),
            ),
            (
                "mutant_T_loadEarlier_cross_thread_mix",
                ("I15_cross_thread_contaminated",),
            ),
            (
                "mutant_V_skip_compact_decision_prompt",
                (
                    "I8_shell_approval_missing",
                    "I8_approval_turn_prompt_duplicated_or_lost",
                    "I19_folded_resume_converges",
                ),
            ),
        ),
    )


def _assert_mutants_killed(
    by_label: dict[str, dict[str, Any]],
    expected: tuple[tuple[str, tuple[str, ...]], ...],
) -> None:
    for label, expected_invs in expected:
        res = by_label[label]
        ce = res["shortestCounterexample"]
        assert res["violatingStates"] > 0, f"{label} survived BFS"
        assert ce is not None
        assert ce["violation"] in expected_invs, (label, ce)


def _wave_r4(tmp_path: Path) -> None:
    # Mutant Z1: rewind detection trusts global threadSeq instead of /history cursor.
    mut_z1 = _copy_static(tmp_path / "mut_z1")
    _replace_once(
        mut_z1 / "thread_nav.js",
        "        const rewound = !retired && (\n",
        "        const rewound = !retired && (\n"
        "          (threadStore.threadSeq(tk) > 0 && latestSeq < threadStore.threadSeq(tk))\n"
        "          ||\n",
    )
    # Mutant Z2: replay drops the pre-replay watermark guard (duplicates events).
    mut_z2 = _copy_static(tmp_path / "mut_z2")
    _replace_once(
        mut_z2 / "turns.js",
        "        && evSeq <= preSeq\n",
        "        && false\n",
    )
    # Mutant Z3: onDelta does not strip cross-step compacted prefix.
    mut_z3 = _copy_static(tmp_path / "mut_z3")
    _replace_once(
        mut_z3 / "turns.js",
        "    if (this.replaying && rawDelta) {",
        "    if (this.replaying && rawDelta && step === view._lastStep) {",
    )
    # Mutant Z4: handleSteerSync does not claim optimistic steer lines on replay.
    mut_z4 = _copy_static(tmp_path / "mut_z4")
    _replace_once(
        mut_z4 / "turns.js",
        "    if (this.replaying && view) {\n      const pendingSteer = Number(view.steerBalance?.get(p.text)) || 0;",
        "    if (false) {\n      const pendingSteer = Number(view.steerBalance?.get(p.text)) || 0;",
    )
    # Mutant Z5: loadTurns ignores view.lastSeq when applying snapshot turn status.
    mut_z5 = _copy_static(tmp_path / "mut_z5")
    _replace_once(
        mut_z5 / "turns.js",
        "        || (this.historicalOnly && snapSeq > 0 && (view.lastSeq || 0) > snapSeq)\n",
        "",
    )
    # Note: Round 4's Mutant Z6 (dropping only liveSeq < view.lastSeq) is now
    # subsumed by historyAppliedSeq dedup, which Mutant V3 mutates directly.

    results = _run_real_bfs(
        [
            ("production", STATIC_URI.rstrip("/")),
            ("mutant_Z1_rewind_uses_global_thread_seq", mut_z1.as_uri()),
            ("mutant_Z2_replay_without_watermark_guard", mut_z2.as_uri()),
            ("mutant_Z3_no_cross_step_delta_dedup", mut_z3.as_uri()),
            ("mutant_Z4_no_optimistic_steer_claim", mut_z4.as_uri()),
            ("mutant_Z5_loadTurns_ignores_view_watermark", mut_z5.as_uri()),
        ]
    )
    by_label = {r["label"]: r for r in results}
    assert by_label["production"]["violatingStates"] == 0, by_label["production"][
        "shortestCounterexample"
    ]
    _assert_mutants_killed(
        by_label,
        (
            (
                "mutant_Z1_rewind_uses_global_thread_seq",
                (
                    "I22_snapshot_forced_view_reset",
                    "I7_reading_reset_to_pinned",
                    "I8_shell_approval_missing",
                ),
            ),
            (
                "mutant_Z2_replay_without_watermark_guard",
                ("I20_idempotent_replay", "I16_approval_seq_bumped_on_replay"),
            ),
            (
                "mutant_Z3_no_cross_step_delta_dedup",
                ("I20_idempotent_replay",),
            ),
            (
                "mutant_Z4_no_optimistic_steer_claim",
                ("I20_idempotent_replay",),
            ),
            (
                "mutant_Z5_loadTurns_ignores_view_watermark",
                ("I21_waiting_and_active_overlap", "I14_approval_resurrected_after_decide"),
            ),
        ),
    )


def test_revalidation_backoff_terminates_on_stuck_retired_epoch() -> None:
    """Termination proof on real ThreadSession: a server stuck on a retired epoch
    triggers at most MAX_HISTORY_RETRIES exponential-backoff revalidations, then
    stops with the rendered snapshot intact and cursor/generation untouched."""
    out = _run_node(
        f"import {{ ThreadSession }} from '{STATIC_URI}session.js';\n"
        f"import {{ threadStore }} from '{STATIC_URI}thread_store.js';\n"
        """
const timers = new Map();
let nextId = 1;
globalThis.setTimeout = (fn, ms = 0) => { const id = nextId++; timers.set(id, { fn, ms }); return id; };
globalThis.clearTimeout = (id) => { timers.delete(id); };
threadStore.reset();
threadStore.adoptEpoch('ep_old');
threadStore.adoptEpoch('ep_new');
const requests = [];
let sseCount = 0;
const session = new ThreadSession({
  fetchImpl: async (url) => new Promise((resolve) => requests.push({ url, resolve })),
  eventSourceFactory: () => {
    sseCount += 1;
    const s = { close() {}, onopen: null };
    queueMicrotask(() => s.onopen?.());
    return s;
  },
});
let histEpoch = 'ep_old';
const handlers = {
  onConnState() {},
  isHistoryStale: () => histEpoch !== threadStore.epoch,
  onHistory(data) {
    histEpoch = data.epoch;
    const merged = threadStore.mergeHistoryActivity('web:t', data, {});
    session.noteSeq(data.latest_seq || 0);
    if (merged.dropped) session.revalidateHistory();
  },
};
const settle = async () => { for (let i = 0; i < 8; i++) await Promise.resolve(); };
const p = session.open('web:t', handlers);
requests[0].resolve({ ok: true, json: async () => ({ epoch: 'ep_old', latest_seq: 42, turns: [], events: [] }) });
await p;
await settle();
const genAfterOpen = session.generation;
const seqAfterOpen = session.lastSeq;
const delays = [];
let served = 1;
for (let i = 0; i < 20; i++) {
  const id = session.reconnectTimer;
  const t = id !== null ? timers.get(id) : null;
  if (!t) break;
  timers.delete(id);
  delays.push(t.ms);
  t.fn();
  await settle();
  while (served < requests.length) {
    requests[served].resolve({ ok: true, json: async () => ({ epoch: 'ep_old', latest_seq: 42, turns: [], events: [] }) });
    served += 1;
    await settle();
  }
}
process.stdout.write(JSON.stringify({
  totalRequests: requests.length,
  delays,
  genAfterOpen,
  genEnd: session.generation,
  seqAfterOpen,
  seqEnd: session.lastSeq,
  retryEnd: session.retryFailures,
  timerPending: session.reconnectTimer !== null,
  epoch: threadStore.epoch,
}));
"""
    )
    assert out["totalRequests"] == 6  # 1 initial + 5 bounded revalidations
    assert out["delays"] == [1500, 3000, 6000, 12000, 12000]
    assert out["genEnd"] == out["genAfterOpen"] == 1
    assert out["seqEnd"] == out["seqAfterOpen"] == 42
    assert out["timerPending"] is False
    assert out["epoch"] == "ep_new"


def test_revalidation_converges_after_sse_drop_when_server_catches_up() -> None:
    """Directed liveness probe on real ThreadSession: retired epoch arms
    revalidation, SSE drops during backoff, then the server catches up. The
    original revalidation timer must survive the SSE error and converge."""
    out = _run_node(
        f"import {{ ThreadSession }} from '{STATIC_URI}session.js';\n"
        f"import {{ threadStore }} from '{STATIC_URI}thread_store.js';\n"
        """
const timers = new Map();
let nextId = 1;
globalThis.setTimeout = (fn, ms = 0) => { const id = nextId++; timers.set(id, { fn, ms }); return id; };
globalThis.clearTimeout = (id) => { timers.delete(id); };
threadStore.reset();
threadStore.adoptEpoch('ep_old');
threadStore.adoptEpoch('ep_new');
const requests = [];
const sources = [];
let serverEpoch = 'ep_old';
const session = new ThreadSession({
  fetchImpl: async (url) => new Promise((resolve) => requests.push({ url, resolve })),
  eventSourceFactory: () => {
    const s = { closed: false, close() { this.closed = true; }, onopen: null, onerror: null };
    sources.push(s);
    queueMicrotask(() => s.onopen?.());
    return s;
  },
});
const handlers = {
  onConnState() {},
  onHistory(data, ctx) {
    const merged = threadStore.mergeHistoryActivity('web:t', data, {});
    session.noteSeq(data.latest_seq || 0);
    if (merged.dropped) session.revalidateHistory();
  },
};
const settle = async () => { for (let i = 0; i < 8; i++) await Promise.resolve(); };
const p = session.open('web:t', handlers);
requests[0].resolve({ ok: true, json: async () => ({ epoch: serverEpoch, latest_seq: 42, turns: [], events: [] }) });
await p;
await settle();
const armedTimer = session.reconnectTimer;
sources.at(-1).onerror();
const timerKept = session.reconnectTimer !== null && session.reconnectTimer === armedTimer;
serverEpoch = 'ep_new';
const t = timers.get(session.reconnectTimer);
if (t) { timers.delete(session.reconnectTimer); t.fn(); }
await settle();
if (requests.length > 1) {
  requests[1].resolve({ ok: true, json: async () => ({ epoch: serverEpoch, latest_seq: 55, turns: [], events: [] }) });
}
await settle();
process.stdout.write(JSON.stringify({
  armed: armedTimer !== null,
  timerKept,
  totalRequests: requests.length,
  seqEnd: session.lastSeq,
  retryEnd: session.retryFailures,
  timerPending: session.reconnectTimer !== null,
  sseOpen: sources.filter((s) => !s.closed).length,
  epoch: threadStore.epoch,
}));
"""
    )
    assert out["armed"] is True
    assert out["timerKept"] is True
    assert out["totalRequests"] == 2
    assert out["seqEnd"] == 55
    assert out["retryEnd"] == 0
    assert out["timerPending"] is False
    assert out["sseOpen"] == 1
    assert out["epoch"] == "ep_new"


def test_exhausted_revalidation_self_heals_on_sse_reconnect_mutant_killed(
    tmp_path: Path,
) -> None:
    """Bounded per cycle, self-healing across cycles: after 5 retries on a stuck
    retired epoch the session goes idle (no busy loop); once the server catches
    up, the next SSE reconnect cycle opens one fresh bounded window and
    converges. Mutant R (never resetting the exhausted counter on SSE reconnect)
    stays permanently stuck on the retired epoch."""
    mut_r = _copy_static(tmp_path / "mut_r")
    _replace_once(
        mut_r / "session.js",
        "    if (this._isHistoryStale(ctx) && this.retryFailures > MAX_HISTORY_RETRIES) {\n"
        "      this.retryFailures = 0;\n"
        "    }\n",
        "",
    )

    def run(static_dir: str) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            _run_node(
                f"import {{ ThreadSession }} from '{static_dir}/session.js';\n"
                f"import {{ threadStore }} from '{static_dir}/thread_store.js';\n"
                """
const timers = new Map();
let nextId = 1;
globalThis.setTimeout = (fn, ms = 0) => { const id = nextId++; timers.set(id, { fn, ms }); return id; };
globalThis.clearTimeout = (id) => { timers.delete(id); };
threadStore.reset();
threadStore.adoptEpoch('ep_old');
threadStore.adoptEpoch('ep_new');
const requests = [];
const sources = [];
let serverEpoch = 'ep_old';
let histEpoch = 'ep_old';
const session = new ThreadSession({
  fetchImpl: async (url) => new Promise((resolve) => requests.push({ url, resolve })),
  eventSourceFactory: () => {
    const s = { closed: false, close() { this.closed = true; }, onopen: null, onerror: null };
    sources.push(s);
    queueMicrotask(() => s.onopen?.());
    return s;
  },
});
const handlers = {
  onConnState() {},
  isHistoryStale: () => histEpoch !== threadStore.epoch,
  onHistory(data, ctx) {
    histEpoch = data.epoch;
    const merged = threadStore.mergeHistoryActivity('web:t', data, {});
    session.noteSeq(data.latest_seq || 0);
    if (merged.dropped) session.revalidateHistory();
  },
};
const settle = async () => { for (let i = 0; i < 8; i++) await Promise.resolve(); };
const drain = async () => {
  let served = 0;
  for (let i = 0; i < 30; i++) {
    while (served < requests.length) {
      requests[served].resolve({ ok: true, json: async () => ({ epoch: serverEpoch, latest_seq: 42, turns: [], events: [] }) });
      served += 1;
      await settle();
    }
    const id = session.reconnectTimer;
    const t = id !== null ? timers.get(id) : null;
    if (!t) break;
    timers.delete(id);
    t.fn();
    await settle();
  }
};
void session.open('web:t', handlers);
await drain();
const idleRequests = requests.length;
const idleRetry = session.retryFailures;
const idleTimer = session.reconnectTimer !== null;
// Server finally catches up; SSE drops and reconnects.
serverEpoch = 'ep_new';
sources.filter((s) => !s.closed).at(-1).onerror();
await drain();
process.stdout.write(JSON.stringify({
  idleRequests, idleRetry, idleTimer,
  totalRequests: requests.length,
  histEpoch,
  retryEnd: session.retryFailures,
}));
""",
            ),
        )

    prod = run(STATIC_URI.rstrip("/"))
    assert prod["idleRequests"] == 6
    assert prod["idleRetry"] == 6
    assert prod["idleTimer"] is False
    assert prod["totalRequests"] == 7
    assert prod["histEpoch"] == "ep_new"
    assert prod["retryEnd"] == 0

    mutant = run(mut_r.as_uri().rstrip("/"))
    assert mutant["idleRequests"] == 6
    assert mutant["totalRequests"] == 6  # stuck: never revalidates again
    assert mutant["histEpoch"] == "ep_old"


def test_epoch_flip_keeps_older_and_newer_live_turns_mutant_killed(
    tmp_path: Path,
) -> None:
    """Deep-latency pruning proof (epoch flip + older loadEarlier page + newer
    live turn): ordinary daemon restarts share one DB with continuous seq, so
    epoch flips must never bypass the created_at-window / snapshot-cursor
    protections. Mutant Q (bypassing them on E1) wrongly deletes both."""
    mut_q = _copy_static(tmp_path / "mut_q")
    _replace_once(
        mut_q / "turns.js",
        "      if (\n        (snapLatest > 0 && view.lastSeq > snapLatest)\n"
        "        || this.isBeforeSnapshotWindow(view, snapCreated, snapFirst)\n"
        "      ) {",
        "      if (\n        meta.epoch !== 'E1' && (\n"
        "          (snapLatest > 0 && view.lastSeq > snapLatest)\n"
        "          || this.isBeforeSnapshotWindow(view, snapCreated, snapFirst)\n"
        "        )\n      ) {",
    )

    def run(static_dir: str) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            _run_node(
                f"import {{ FeedView }} from '{static_dir}/turns.js';\n"
                f"import {{ threadStore }} from '{static_dir}/thread_store.js';\n"
                """
threadStore.reset();
threadStore.adoptEpoch('E0');
const feed = makeFeedView(FeedView);
feed.applyHistory([{
  task_id: 'T_TAIL', session_id: 'S', specialist: 'main', kind: 'ingress',
  status: 'done', prompt: 'tail', sender: 'user', created_at: '2026-12-16T16:40:00Z',
  first_seq: 50, last_seq: 55,
}], [], { epoch: 'E0', latestSeq: 60, hasMoreTurns: true });
feed.applyHistory([{
  task_id: 'T_OLD', session_id: 'S', specialist: 'main', kind: 'ingress',
  status: 'done', prompt: 'older page', sender: 'user', created_at: '2026-12-16T15:00:00Z',
  first_seq: 5, last_seq: 8,
}], [], { epoch: 'E0', prepend: true, historicalOnly: true, preserveScroll: true, hasMoreTurns: false });
feed.applyEvent({
  seq: 500, thread_key: '', task_id: 'T_LIVE', session_id: 'S', specialist: 'main',
  kind: 'task_started', created_at: '2026-12-16T16:45:00Z',
  payload: { status: 'running', kind: 'ingress', prompt: 'live before restart', created_at: '2026-12-16T16:45:00Z' },
});
threadStore.adoptEpoch('E1');
feed.applyHistory([{
  task_id: 'T_TAIL', session_id: 'S', specialist: 'main', kind: 'ingress',
  status: 'done', prompt: 'tail', sender: 'user', created_at: '2026-12-16T16:40:00Z',
  first_seq: 50, last_seq: 55,
}], [], { epoch: 'E1', latestSeq: 300, historicalOnly: true, backfillOpen: true, preserveScroll: true, hasMoreTurns: true });
process.stdout.write(JSON.stringify({
  keptOld: feed.turns.has('T_OLD'),
  keptLive: feed.turns.has('T_LIVE'),
  loadMoreHidden: !feed.loadMoreBtn,
}));
""",
            ),
        )

    prod = run(STATIC_URI.rstrip("/"))
    assert prod == {"keptOld": True, "keptLive": True, "loadMoreHidden": True}

    mutant = run(mut_q.as_uri().rstrip("/"))
    assert mutant["keptOld"] is False
    assert mutant["keptLive"] is False


def test_round3_rewind_poll_and_empty_snapshot_mutants_killed(
    tmp_path: Path,
) -> None:
    """Directed mutant-kill probes for Round 3 deep-latency scenarios:
    W (server DB reset rewind must reset SSE cursor + full reload),
    X (periodic activity poll restarts exhausted revalidation while SSE stays live),
    Y (empty snapshot never prunes a live turn that arrived in flight)."""
    mut_w = _copy_static(tmp_path / "mut_w")
    _replace_once(
        mut_w / "thread_nav.js",
        "        if (rewound) {\n          session.lastSeq = latestSeq;\n        }",
        "",
    )
    _replace_once(
        mut_w / "thread_nav.js",
        "        if (!rewound && !fromSnapshot && (hasNewerLive || wasDomReady)) {",
        "        if (hasNewerLive || wasDomReady) {",
    )
    mut_x = _copy_static(tmp_path / "mut_x")
    _replace_once(
        mut_x / "thread_nav.js",
        "      if (\n        session\n        && feed?.domReady\n"
        "        && session.reconnectTimer === null\n"
        "        && session.retryFailures > 5\n"
        "        && session.isHistoryStale?.()\n      ) {\n"
        "        session.retryFailures = 0;\n"
        "        session.revalidateHistory();\n      }\n",
        "",
    )
    mut_y = _copy_static(tmp_path / "mut_y")
    _replace_once(
        mut_y / "turns.js",
        "    if (\n      !turns.length\n"
        "      || (meta.epoch && threadStore.epoch && meta.epoch !== threadStore.epoch)\n"
        "    ) {",
        "    if (meta.epoch && threadStore.epoch && meta.epoch !== threadStore.epoch) {",
    )

    def run_rewind(static_dir: str) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            _run_node(
                f"import {{ FeedView }} from '{static_dir}/turns.js';\n"
                f"import {{ ThreadNavigator }} from '{static_dir}/thread_nav.js';\n"
                f"import {{ ThreadSession }} from '{static_dir}/session.js';\n"
                f"import {{ ThreadListModel }} from '{static_dir}/sidebar.js';\n"
                f"import {{ threadStore }} from '{static_dir}/thread_store.js';\n"
                """
globalThis.history = { replaceState() {} };
globalThis.location = { hash: '#web:R' };
const pend = [];
const sources = [];
const feed = makeFeedView(FeedView);
const model = new ThreadListModel();
model.setThreads([{ thread_key: 'web:R', title: 'R', updated_at: '' }], '', [], {});
const session = new ThreadSession({
  fetchImpl: async (url) => new Promise((resolve) => pend.push({ url, resolve })),
  eventSourceFactory: (url) => { const s = { url, close() {}, onopen() {} }; sources.push(s); return s; },
});
const api = async () => ({ ok: true, json: async () => ({ threads: [], groups: [] }) });
const noop = () => {};
const nav = new ThreadNavigator('web:R', {
  doc: fakeDoc, model, sidebar: { findScrollable: () => null }, feed, session, api,
  agentBar: null,
  composer: { activateThread: noop, focus: noop, drafts: { saved: new Map(), failed: new Map() } },
  palette: { isOpen: () => false, close: noop }, isMobile: () => false, setMobilePage: noop,
});
nav.syncTitlebar = noop; nav.renderLists = noop; nav.syncRunningUi = noop;
threadStore.reset();
threadStore.adoptEpoch('E1');
const p0 = nav.open('web:R');
pend[0].resolve({ ok: true, json: async () => ({
  epoch: 'E1', latest_seq: 400, turns: [{ task_id: 'OLD_E1', specialist: 'main', kind: 'ingress', status: 'done', prompt: 'old db', created_at: '2026-12-16T16:00:00Z', first_seq: 390, last_seq: 400 }], events: [],
}) });
await p0;
for (let i = 0; i < 5; i++) await Promise.resolve();
session.noteSeq(500);
threadStore.adoptEpoch('E2');
const p1 = session.openHistory(session._ctx, true);
pend[1].resolve({ ok: true, json: async () => ({
  epoch: 'E2', latest_seq: 80, turns: [{ task_id: 'NEW_E2', specialist: 'main', kind: 'ingress', status: 'done', prompt: 'new db', created_at: '2026-12-16T16:01:00Z', first_seq: 70, last_seq: 80 }], events: [],
}) });
await p1;
for (let i = 0; i < 5; i++) await Promise.resolve();
process.stdout.write(JSON.stringify({
  lastSeq: session.lastSeq,
  sseUrl: sources.at(-1).url,
  keptOld: feed.turns.has('OLD_E1'),
  keptNew: feed.turns.has('NEW_E2'),
}));
""",
            ),
        )

    prod_w = run_rewind(STATIC_URI.rstrip("/"))
    assert prod_w["lastSeq"] == 80
    assert "after_seq=80" in prod_w["sseUrl"]
    assert prod_w["keptOld"] is False
    assert prod_w["keptNew"] is True
    mut_out_w = run_rewind(mut_w.as_uri().rstrip("/"))
    # _deliverRevalidated also resubscribes on epoch change, but without the
    # rewound guard the old-epoch view is never reset (stale turns kept).
    assert mut_out_w["keptOld"] is True

    def run_poll(static_dir: str) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            _run_node(
                f"import {{ FeedView }} from '{static_dir}/turns.js';\n"
                f"import {{ ThreadNavigator }} from '{static_dir}/thread_nav.js';\n"
                f"import {{ ThreadSession }} from '{static_dir}/session.js';\n"
                f"import {{ ThreadListModel }} from '{static_dir}/sidebar.js';\n"
                f"import {{ threadStore }} from '{static_dir}/thread_store.js';\n"
                """
const timers = new Map();
let nextId = 1;
globalThis.setTimeout = (fn, ms = 0) => { const id = nextId++; timers.set(id, { fn, ms }); return id; };
globalThis.clearTimeout = (id) => { timers.delete(id); };
globalThis.history = { replaceState() {} };
globalThis.location = { hash: '#web:P' };
const pend = [];
const feed = makeFeedView(FeedView);
const model = new ThreadListModel();
model.setThreads([{ thread_key: 'web:P', title: 'P', updated_at: '' }], '', [], {});
const session = new ThreadSession({
  fetchImpl: async (url) => new Promise((resolve) => pend.push({ url, resolve })),
  eventSourceFactory: () => ({ close() {}, onopen() {} }),
});
const api = async () => ({ ok: true, json: async () => ({ epoch: 'E2', threads: [], groups: [] }) });
const noop = () => {};
const nav = new ThreadNavigator('web:P', {
  doc: fakeDoc, model, sidebar: { findScrollable: () => null }, feed, session, api,
  agentBar: null,
  composer: { activateThread: noop, focus: noop, drafts: { saved: new Map(), failed: new Map() } },
  palette: { isOpen: () => false, close: noop }, isMobile: () => false, setMobilePage: noop,
});
nav.syncTitlebar = noop; nav.renderLists = noop; nav.syncRunningUi = noop;
threadStore.reset();
threadStore.adoptEpoch('E1');
threadStore.adoptEpoch('E2');
void nav.open('web:P');
let served = 0;
const serve = async (ep) => {
  while (served < pend.length) {
    pend[served].resolve({ ok: true, json: async () => ({ epoch: ep, latest_seq: 100, turns: [], events: [] }) });
    served += 1;
    for (let i = 0; i < 6; i++) await Promise.resolve();
  }
};
await serve('E1');
for (let i = 0; i < 10 && session.reconnectTimer !== null; i++) {
  const id = session.reconnectTimer;
  const t = timers.get(id); timers.delete(id); t.fn();
  for (let k = 0; k < 6; k++) await Promise.resolve();
  await serve('E1');
}
const beforePoll = pend.length;
await nav.refreshActivity();
for (let k = 0; k < 6; k++) await Promise.resolve();
const armedAfterPoll = session.reconnectTimer !== null;
if (armedAfterPoll) {
  const id = session.reconnectTimer;
  const t = timers.get(id); timers.delete(id); t.fn();
  for (let k = 0; k < 6; k++) await Promise.resolve();
}
await serve('E2');
process.stdout.write(JSON.stringify({
  beforePoll, armedAfterPoll, histEpoch: feed.historyMeta?.epoch,
}));
""",
            ),
        )

    prod_x = run_poll(STATIC_URI.rstrip("/"))
    assert prod_x["beforePoll"] == 6
    assert prod_x["armedAfterPoll"] is True
    assert prod_x["histEpoch"] == "E2"
    mut_out_x = run_poll(mut_x.as_uri().rstrip("/"))
    assert mut_out_x["armedAfterPoll"] is False
    assert mut_out_x["histEpoch"] == "E1"

    def run_empty(static_dir: str) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            _run_node(
                f"import {{ FeedView }} from '{static_dir}/turns.js';\n"
                """
const feed = makeFeedView(FeedView);
feed.applyHistory([], [], { latestSeq: 0, hasMoreTurns: false });
feed.applyEvent({
  seq: 50, task_id: 'LIVE_NEW', session_id: 'S', specialist: 'main',
  kind: 'task_started', created_at: '2026-12-16T16:50:00Z',
  payload: { status: 'running', kind: 'ingress', prompt: 'raced in', created_at: '2026-12-16T16:50:00Z' },
});
feed.applyHistory([], [], { latestSeq: 0, historicalOnly: true, backfillOpen: true, preserveScroll: true, hasMoreTurns: false });
process.stdout.write(JSON.stringify({ kept: feed.turns.has('LIVE_NEW') }));
""",
            ),
        )

    assert run_empty(STATIC_URI.rstrip("/"))["kept"] is True
    assert run_empty(mut_y.as_uri().rstrip("/"))["kept"] is False


def _wave_r5(
    tmp_path: Path,
) -> None:
    # Mutant W1: onDelta only aligns cross-step deltas (same-step duplicates).
    mut_w1 = _copy_static(tmp_path / "mut_w1")
    _replace_once(
        mut_w1 / "turns.js",
        "    if (this.replaying && rawDelta) {",
        "    if (this.replaying && rawDelta && step !== view._lastStep) {",
    )
    # Mutant W2: alignReplayDelta ignores sealed segments (composeText).
    mut_w2 = _copy_static(tmp_path / "mut_w2")
    _replace_once(
        mut_w2 / "turn_view.js",
        "      const sealedFull = this._segments.length ? full : '';",
        "      const sealedFull = '';",
    )
    _replace_once(
        mut_w2 / "turn_view.js",
        "      candidates = [raw, full];",
        "      candidates = [raw];",
    )
    # Mutant W3: terminal views drop late steered echoes during replay.
    mut_w3 = _copy_static(tmp_path / "mut_w3")
    _replace_once(
        mut_w3 / "turns.js",
        "    return state === 'steered' || state === 'switched';",
        "    return state === 'switched';",
    )
    # Mutant W4: in-place retry with unchanged started_at never reopens terminal.
    mut_w4 = _copy_static(tmp_path / "mut_w4")
    _replace_once(
        mut_w4 / "turns.js",
        "      if (!view?.terminal || !ACTIVE_STATUSES.has(turn.status)) {\n        continue;\n      }",
        "      if (true) {\n        continue;\n      }",
    )
    _replace_once(
        mut_w4 / "turns.js",
        "      && !(\n        Number(ev?.seq) > (",
        "      && (\n        false && Number(ev?.seq) > (",
    )
    # Mutant W5: compact decision fold skips resume-latch consumption.
    mut_w5 = _copy_static(tmp_path / "mut_w5")
    _replace_once(
        mut_w5 / "turns.js",
        "        this.linkResumedTurn(\n"
        "          turn.task_id,\n"
        "          prior,\n"
        "          turn.specialist || prior.spec,\n"
        "          turn.session_id,\n"
        "        );",
        "        prior.resetDeltaPrefixesForTask?.(turn.task_id);\n"
        "        this.turns.set(turn.task_id, prior);",
    )

    results = _run_real_bfs(
        [
            ("production", STATIC_URI.rstrip("/")),
            ("mutant_W1_same_step_delta_unaligned", mut_w1.as_uri()),
            ("mutant_W2_sealed_segments_ignored", mut_w2.as_uri()),
            ("mutant_W3_terminal_drops_late_steer", mut_w3.as_uri()),
            ("mutant_W4_no_inplace_retry_reopen", mut_w4.as_uri()),
        ],
        profile="extended",
        depth=7,
    )
    by_label = {r["label"]: r for r in results}
    assert by_label["production"]["violatingStates"] == 0, by_label["production"][
        "shortestCounterexample"
    ]
    _assert_mutants_killed(
        by_label,
        (
            ("mutant_W1_same_step_delta_unaligned", ("I20_idempotent_replay",)),
            (
                "mutant_W2_sealed_segments_ignored",
                ("I25_sealed_delta_aligned", "I20_idempotent_replay"),
            ),
            ("mutant_W3_terminal_drops_late_steer", ("I23_late_terminal_steer_kept", "I30_reconcile_terminal_late_events")),
            ("mutant_W4_no_inplace_retry_reopen", ("I24_inplace_retry_reopened",)),
        ),
    )
    prod_w5 = _run_w5_folded_latch(STATIC_URI.rstrip("/"))
    assert prod_w5 == {"folded": True, "approvalId": "AP_NEW"}
    mut_w5_out = _run_w5_folded_latch(mut_w5.as_uri().rstrip("/"))
    assert mut_w5_out["folded"] is True
    assert mut_w5_out["approvalId"] != "AP_NEW"


def _run_w5_folded_latch(static_dir: str) -> dict[str, Any]:
    return cast(
        dict[str, Any],
        _run_node(
            f"import {{ FeedView }} from '{static_dir}/turns.js';\n"
            f"import {{ ThreadNavigator }} from '{static_dir}/thread_nav.js';\n"
            f"import {{ ThreadSession }} from '{static_dir}/session.js';\n"
            f"import {{ ThreadListModel }} from '{static_dir}/sidebar.js';\n"
            f"import {{ threadStore }} from '{static_dir}/thread_store.js';\n"
            "globalThis.history = { replaceState() {} };\n"
            "globalThis.location = { hash: '' };\n"
            "const TK = 'web:r5w5';\n"
            "const noop = () => {};\n"
            "const timers = new Map(); let nextTid = 1;\n"
            "globalThis.setTimeout = (fn, ms = 0) => { const id = nextTid++; timers.set(id, { fn, ms }); return id; };\n"
            "globalThis.clearTimeout = (id) => { timers.delete(id); };\n"
            "const pend = []; const sources = [];\n"
            "const feed = makeFeedView(FeedView, { currentThread: () => TK, activeAgent: () => 'main' });\n"
            "const model = new ThreadListModel();\n"
            "model.setThreads([{ thread_key: TK, title: 'R', updated_at: '' }], '', [], {});\n"
            "const session = new ThreadSession({\n"
            "  fetchImpl: (url) => new Promise((resolve) => pend.push({ url, resolve })),\n"
            "  eventSourceFactory: (url) => { const s = { url, close() {}, onopen() {} }; sources.push(s); return s; },\n"
            "});\n"
            "const api = async () => ({ ok: true, json: async () => ({ threads: [], groups: [] }) });\n"
            "const nav = new ThreadNavigator(TK, {\n"
            "  doc: fakeDoc, model, sidebar: { findScrollable: () => null }, feed, session, api, agentBar: null,\n"
            "  composer: { activateThread: noop, focus: noop, drafts: { saved: new Map(), failed: new Map() } },\n"
            "  palette: { isOpen: () => false, close: noop }, isMobile: () => false, setMobilePage: noop,\n"
            "});\n"
            "nav.syncTitlebar = noop; nav.renderLists = noop; nav.syncRunningUi = noop;\n"
            "const u1 = { task_id: 'U1', session_id: 'S_main', specialist: 'main', kind: 'ingress', status: 'need_decision', prompt: 'first q', sender: 'user', sender_specialist: '', created_at: '2026-12-16T16:39:31Z', first_seq: 10, last_seq: 15 };\n"
            "const p0 = nav.open(TK);\n"
            "pend[0].resolve({ ok: true, json: async () => ({ epoch: 'E0', latest_seq: 15, turns: [u1], events: [{ seq: 15, thread_key: TK, kind: 'need_decision', task_id: 'U1', session_id: 'S_main', specialist: 'main', payload: { approval_id: 'AP_OLD', text: 'first?' } }], agents: [], dispatch_tasks: [] }) });\n"
            "await p0;\n"
            "for (let i = 0; i < 6; i++) await Promise.resolve();\n"
            "feed.applyEvent({ seq: 16, thread_key: TK, kind: 'state_sync', task_id: 'U1', session_id: 'S_main', specialist: 'main', payload: { state: 'decided', decision: 'approve' } });\n"
            "const p1 = nav.reloadCurrent();\n"
            "pend[pend.length - 1].resolve({ ok: true, json: async () => ({ epoch: 'E0', latest_seq: 23, turns: [\n"
            "  { ...u1, status: 'done', last_seq: 20 },\n"
            "  { task_id: 'U2', session_id: 'S_main', specialist: 'main', kind: 'ingress', status: 'need_decision', prompt: '[Decision from web: approve]', sender: 'user', sender_specialist: '', parent_task_id: 'U1', created_at: '2026-12-16T16:40:00Z', first_seq: 21, last_seq: 23 },\n"
            "], events: [{ seq: 23, thread_key: TK, kind: 'need_decision', task_id: 'U2', session_id: 'S_main', specialist: 'main', payload: { approval_id: 'AP_NEW', text: 'second?' } }], agents: [], dispatch_tasks: [] }) });\n"
            "await p1;\n"
            "for (let i = 0; i < 6; i++) await Promise.resolve();\n"
            "const v = feed.turns.get('U2');\n"
            "process.stdout.write(JSON.stringify({ folded: v === feed.turns.get('U1'), approvalId: v?.approval?.id || null }));\n"
        ),
    )


def _wave_r6(
    tmp_path: Path,
) -> None:
    # Mutant V1: call .some directly on the NodeList returned by querySelectorAll.
    mut_v1 = _copy_static(tmp_path / "mut_v1")
    _replace_once(
        mut_v1 / "turns.js",
        "    return Array.from(peerLines).some(",
        "    return peerLines.some(",
    )
    # Mutant V2: strip cross-step prefixes even for single-step deltas.
    mut_v2 = _copy_static(tmp_path / "mut_v2")
    _replace_once(
        mut_v2 / "turn_view.js",
        "    } else if (Number(firstSeq) > 0) {\n      candidates = sameStep ? [stepPrefix, currentStepText] : [stepPrefix];",
        "    } else if (Number(firstSeq) > 0) {\n      candidates = [stepPrefix, currentStepText, raw, full];",
    )
    # Mutant V3: live SSE events at historyAppliedSeq re-apply (duplicate error).
    mut_v3 = _copy_static(tmp_path / "mut_v3")
    _replace_once(
        mut_v3 / "turns.js",
        "          || liveSeq <= (existing.historyAppliedSeq || 0)\n",
        "",
    )
    _replace_once(
        mut_v3 / "turns.js",
        "    if (!this.replaying && view.terminal && view.root.querySelector?.('.err-box')) {\n      return;\n    }\n",
        "",
    )
    # Mutant V4: PromptNavigator ignores .peer-input-line consult prompts.
    mut_v4 = _copy_static(tmp_path / "mut_v4")
    _replace_once(
        mut_v4 / "prompt_nav.js",
        "      const peerLines = view.root.querySelectorAll?.('.peer-input-line') || [];",
        "      const peerLines = [];",
    )

    results = _run_real_bfs(
        [
            ("production", STATIC_URI.rstrip("/")),
            ("mutant_V1_nodelist_some", mut_v1.as_uri()),
            ("mutant_V2_cross_step_prefix_strip", mut_v2.as_uri()),
            ("mutant_V3_no_history_seq_dedup", mut_v3.as_uri()),
            ("mutant_V4_nav_ignores_peer_lines", mut_v4.as_uri()),
        ],
        profile="extended",
        depth=7,
    )
    by_label = {r["label"]: r for r in results}
    assert by_label["production"]["violatingStates"] == 0, by_label["production"][
        "shortestCounterexample"
    ]
    _assert_mutants_killed(
        by_label,
        (
            (
                "mutant_V1_nodelist_some",
                (
                    "I0_uncaught_exception",
                    "I1_prompt_lost",
                    "I8_approval_turn_prompt_duplicated_or_lost",
                    "I27_consult_peer_indexed",
                ),
            ),
            ("mutant_V2_cross_step_prefix_strip", ("I26_cross_step_prefix_preserved", "I31_multistep_first_seq_aligned")),
            ("mutant_V3_no_history_seq_dedup", ("I20_idempotent_replay",)),
            ("mutant_V4_nav_ignores_peer_lines", ("I27_consult_peer_indexed",)),
        ),
    )


def _wave_r7(
    tmp_path: Path,
) -> None:
    # Mutant X1: alignReplayDelta ignores whole-turn candidates on first_seq blocks.
    mut_x1 = _copy_static(tmp_path / "mut_x1")
    _replace_once(
        mut_x1 / "turn_view.js",
        "      wholeTurnCandidates = [raw, full];",
        "      wholeTurnCandidates = [];",
    )
    # Mutant X2: reconcileHistory drops steered/attachments on terminal views.
    mut_x2 = _copy_static(tmp_path / "mut_x2")
    _replace_once(
        mut_x2 / "turns.js",
        "        if (view?.terminal && !isTerminalReplayEventAllowed(ev)) {",
        "        if (view?.terminal && ev.kind !== 'final' && ev.kind !== 'need_decision') {",
    )
    # Mutant X3: dispatch card peer nav depends on mutable view.source.role.
    mut_x3 = _copy_static(tmp_path / "mut_x3")
    _replace_once(
        mut_x3 / "prompt_nav.js",
        "      if (card?.root) {",
        "      if (card?.root && entrySourceRole(view, null) === 'peer') {",
    )
    _replace_once(
        mut_x3 / "turn_view.js",
        "        role: keepPeerRole ? 'peer' : next.role,",
        "        role: next.role,",
    )
    # Mutant X4: window start anchors on pinned active rows and ignores first_seq.
    mut_x4 = _copy_static(tmp_path / "mut_x4")
    _replace_once(
        mut_x4 / "turns.js",
        "    const settled = rows.filter((t) => TERMINAL.has(t?.status) || t?.status === 'blocked');",
        "    const settled = rows;",
    )
    _replace_once(
        mut_x4 / "turns.js",
        "      if (view.createdAt < snapCreated) {\n        return true;\n      }",
        "      return view.createdAt < snapCreated;",
    )

    results = _run_real_bfs(
        [
            ("production", STATIC_URI.rstrip("/")),
            ("mutant_X1_no_first_seq_whole_turn_align", mut_x1.as_uri()),
            ("mutant_X2_reconcile_drops_terminal_steer", mut_x2.as_uri()),
            ("mutant_X3_dispatch_peer_nav_lost_on_fold", mut_x3.as_uri()),
            ("mutant_X4_same_second_window_prunes", mut_x4.as_uri()),
        ],
        profile="extended",
        depth=7,
    )
    by_label = {r["label"]: r for r in results}
    assert by_label["production"]["violatingStates"] == 0, by_label["production"][
        "shortestCounterexample"
    ]
    _assert_mutants_killed(
        by_label,
        (
            ("mutant_X1_no_first_seq_whole_turn_align", ("I31_multistep_first_seq_aligned",)),
            ("mutant_X2_reconcile_drops_terminal_steer", ("I30_reconcile_terminal_late_events",)),
            ("mutant_X3_dispatch_peer_nav_lost_on_fold", ("I29_dispatch_peer_nav_kept",)),
            ("mutant_X4_same_second_window_prunes", ("I28_same_second_page_kept",)),
        ),
    )


def _wave_r8(
    tmp_path: Path,
) -> None:
    # Mutant Y1: window start uses min(created_at) over all rows (pinned active).
    mut_y1 = _copy_static(tmp_path / "mut_y1")
    _replace_once(
        mut_y1 / "turns.js",
        "    const settled = rows.filter((t) => TERMINAL.has(t?.status) || t?.status === 'blocked');",
        "    const settled = rows;",
    )
    # Mutant Y2: no partial suffix/prefix overlap dedup for merged SSE frames.
    mut_y2 = _copy_static(tmp_path / "mut_y2")
    _replace_once(
        mut_y2 / "turns.js",
        "          if (\n            overlap > 0\n",
        "          if (\n            false && overlap > 0\n",
    )
    # Mutant Y3: explicit missing parent_task_id falls back to session fold.
    mut_y3 = _copy_static(tmp_path / "mut_y3")
    _replace_once(
        mut_y3 / "turns.js",
        "      const prior = parentId\n"
        "        ? (parentView && parentView.key !== turn.task_id ? parentView : null)\n"
        "        : this.findPriorSessionTurn(turn.session_id, turn.task_id);",
        "      const prior =\n"
        "        parentView && parentView.key !== turn.task_id\n"
        "          ? parentView\n"
        "          : this.findPriorSessionTurn(turn.session_id, turn.task_id);",
    )
    # Mutant Y4: epoch switch ignores per-turn sequence regression.
    mut_y4 = _copy_static(tmp_path / "mut_y4")
    _replace_once(
        mut_y4 / "thread_nav.js",
        "          || perTurnRegressed\n",
        "",
    )

    results = _run_real_bfs(
        [
            ("production", STATIC_URI.rstrip("/")),
            ("mutant_Y1_pinned_window_prunes_older", mut_y1.as_uri()),
            ("mutant_Y2_no_partial_sse_overlap_dedup", mut_y2.as_uri()),
            ("mutant_Y3_orphan_decision_folds_into_peer", mut_y3.as_uri()),
            ("mutant_Y4_ignore_per_turn_epoch_rewind", mut_y4.as_uri()),
        ],
        profile="extended",
        depth=6,
    )
    by_label = {r["label"]: r for r in results}
    assert by_label["production"]["violatingStates"] == 0, by_label["production"][
        "shortestCounterexample"
    ]
    _assert_mutants_killed(
        by_label,
        (
            ("mutant_Y1_pinned_window_prunes_older", ("I28_same_second_page_kept",)),
            ("mutant_Y2_no_partial_sse_overlap_dedup", ("I33_partial_sse_overlap_dedup",)),
            ("mutant_Y3_orphan_decision_folds_into_peer", ("I34_orphan_decision_not_folded",)),
            ("mutant_Y4_ignore_per_turn_epoch_rewind", ("I35_per_turn_epoch_rewind_resets",)),
        ),
    )


def _wave_r9(
    tmp_path: Path,
) -> None:
    # Mutant Z9a: partial-overlap dedup compares whole-turn _rawText (swallows
    # repeated step text such as 'OK' at step 3).
    mut_z9a = _copy_static(tmp_path / "mut_z9a")
    _replace_once(
        mut_z9a / "turns.js",
        "          const renderedCandidates = [prefix, currentStepText].filter(Boolean);",
        "          const renderedCandidates = [existing._rawText || prefix].filter(Boolean);",
    )
    # Mutant Z9b: ghost pruning ignores the fresh tail window ids (withEarlier
    # prepended pages + pinned active rows shift the window start).
    mut_z9b = _copy_static(tmp_path / "mut_z9b")
    _replace_once(
        mut_z9b / "turns.js",
        "    if (tailTurnIds) {",
        "    if (false) {",
    )

    results = _run_real_bfs(
        [
            ("production", STATIC_URI.rstrip("/")),
            ("mutant_Z9a_wholeturn_overlap_swallow", mut_z9a.as_uri()),
        ],
        profile="extended",
        depth=6,
    )
    by_label = {r["label"]: r for r in results}
    assert by_label["production"]["violatingStates"] == 0, by_label["production"][
        "shortestCounterexample"
    ]
    _assert_mutants_killed(
        by_label,
        (
            ("mutant_Z9a_wholeturn_overlap_swallow", ("I36_repeated_step_text_kept",)),
        ),
    )

    # Directed probe: sliding-window merged withEarlier snapshot must keep the
    # tail-slid T21..T25 page (mutant ignoring tailTurnIds prunes them).
    def run_sliding_window(static_dir: str) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            _run_node(
                f"import {{ FeedView }} from '{static_dir}/turns.js';\n"
                "const feed = makeFeedView(FeedView, { currentThread: () => 'web:A' });\n"
                "const mk = (n) => ({\n"
                "  task_id: 'T' + n, session_id: 'S_main', specialist: 'main', kind: 'ingress',\n"
                "  status: 'done', prompt: 'p' + n, sender: 'user', sender_specialist: '',\n"
                "  created_at: '2026-12-16T16:' + String(Math.floor(n / 2)).padStart(2, '0') + ':' + (n % 2 ? '30' : '00') + 'Z',\n"
                "  updated_at: '2026-12-16T16:' + String(Math.floor(n / 2)).padStart(2, '0') + ':' + (n % 2 ? '30' : '00') + 'Z',\n"
                "  first_seq: n * 10, last_seq: n * 10 + 5,\n"
                "});\n"
                "const early = []; for (let n = 1; n <= 25; n++) early.push(mk(n));\n"
                "feed.applyHistory(early, [], { latestSeq: 255, hasMoreTurns: true });\n"
                "const merged = []; for (let n = 1; n <= 20; n++) merged.push(mk(n));\n"
                "for (let n = 26; n <= 65; n++) merged.push(mk(n));\n"
                "const tailIds = []; for (let n = 26; n <= 65; n++) tailIds.push('T' + n);\n"
                "feed.applyHistory(merged, [], { historicalOnly: true, backfillOpen: true, hasMoreTurns: true, latestSeq: 655, tailTurnIds: tailIds });\n"
                "process.stdout.write(JSON.stringify({ keptT21: feed.turns.has('T21'), keptT25: feed.turns.has('T25'), keptT65: feed.turns.has('T65') }));\n"
            ),
        )

    prod_sliding = run_sliding_window(STATIC_URI.rstrip("/"))
    assert prod_sliding == {"keptT21": True, "keptT25": True, "keptT65": True}
    mut_sliding = run_sliding_window(mut_z9b.as_uri().rstrip("/"))
    assert mut_sliding["keptT21"] is False
    # Directed mutant check: per-turn epoch rewind must compare max(last_seq)
    # across all task_ids folded into a view (T1@20 + resumed T2@45).
    mut_z9c = _copy_static(tmp_path / "mut_z9c")
    _replace_once(
        mut_z9c / "thread_nav.js",
        "        const maxSeqByView = new Map();\n"
        "        for (const t of data.turns || []) {\n"
        "          const v = t?.task_id && feed?.turns?.get(t.task_id);\n"
        "          const tSeq = Number(t?.last_seq) || 0;\n"
        "          if (!v || tSeq <= 0) continue;\n"
        "          maxSeqByView.set(v, Math.max(maxSeqByView.get(v) || 0, tSeq));\n"
        "        }",
        "        const maxSeqByView = new Map();\n"
        "        for (const t of data.turns || []) {\n"
        "          const v = t?.task_id && feed?.turns?.get(t.task_id);\n"
        "          const tSeq = Number(t?.last_seq) || 0;\n"
        "          if (!v || tSeq <= 0) continue;\n"
        "          if (!maxSeqByView.has(v)) maxSeqByView.set(v, tSeq);\n"
        "        }",
    )

    def run_folded_epoch(static_dir: str) -> dict[str, Any]:
        return cast(
            dict[str, Any],
            _run_node(
                f"import {{ FeedView }} from '{static_dir}/turns.js';\n"
                f"import {{ ThreadNavigator }} from '{static_dir}/thread_nav.js';\n"
                f"import {{ ThreadSession }} from '{static_dir}/session.js';\n"
                f"import {{ ThreadListModel }} from '{static_dir}/sidebar.js';\n"
                f"import {{ threadStore }} from '{static_dir}/thread_store.js';\n"
                "globalThis.history = { replaceState() {} };\n"
                "globalThis.location = { hash: '' };\n"
                "const TK = 'web:r9f';\n"
                "const HIST = { epoch: 'E1', activity_seq: 45, latest_seq: 45, turns: [], events: [], agents: [], dispatch_tasks: [] };\n"
                "const noop = () => {};\n"
                "const timers = new Map(); let nextTid = 1;\n"
                "globalThis.setTimeout = (fn, ms = 0) => { const id = nextTid++; timers.set(id, { fn, ms }); return id; };\n"
                "globalThis.clearTimeout = (id) => { timers.delete(id); };\n"
                "const pend = [];\n"
                "const sources = [];\n"
                "const feed = makeFeedView(FeedView, { currentThread: () => TK });\n"
                "const model = new ThreadListModel();\n"
                "model.setThreads([{ thread_key: TK, title: 'R', updated_at: '' }], '', [], {});\n"
                "const session = new ThreadSession({\n"
                "  fetchImpl: (url) => new Promise((resolve) => pend.push({ url, resolve })),\n"
                "  eventSourceFactory: (url) => { const s = { url, close() {}, onopen() {} }; sources.push(s); return s; },\n"
                "});\n"
                "const api = async () => ({ ok: true, json: async () => ({ threads: [], groups: [] }) });\n"
                "const nav = new ThreadNavigator(TK, {\n"
                "  doc: fakeDoc, model, sidebar: { findScrollable: () => null }, feed, session, api, agentBar: null,\n"
                "  composer: { activateThread: noop, focus: noop, drafts: { saved: new Map(), failed: new Map() } },\n"
                "  palette: { isOpen: () => false, close: noop }, isMobile: () => false, setMobilePage: noop,\n"
                "});\n"
                "nav.syncTitlebar = noop; nav.renderLists = noop; nav.syncRunningUi = noop;\n"
                "threadStore.reset();\n"
                "threadStore.adoptEpoch('E1');\n"
                "const t1 = { task_id: 'T1', session_id: 'S_main', specialist: 'main', kind: 'ingress', status: 'done', prompt: 'first', sender: 'user', sender_specialist: '', created_at: '2026-12-16T16:00:00Z', first_seq: 15, last_seq: 20 };\n"
                "const t2 = { task_id: 'T2', session_id: 'S_main', specialist: 'main', kind: 'ingress', status: 'done', prompt: '[Decision from web: approve]', sender: 'user', sender_specialist: '', parent_task_id: 'T1', created_at: '2026-12-16T16:01:00Z', first_seq: 40, last_seq: 45 };\n"
                "const p0 = nav.open(TK);\n"
                "pend[0].resolve({ ok: true, json: async () => ({ ...HIST, epoch: 'E1', latest_seq: 45, turns: [t1, t2] }) });\n"
                "await p0;\n"
                "for (let i = 0; i < 6; i++) await Promise.resolve();\n"
                "const view = feed.turns.get('T1');\n"
                "threadStore.adoptEpoch('E2');\n"
                "const p1 = nav.reloadCurrent();\n"
                "pend[pend.length - 1].resolve({ ok: true, json: async () => ({ ...HIST, epoch: 'E2', latest_seq: 60, turns: [t1, t2] }) });\n"
                "await p1;\n"
                "for (let i = 0; i < 6; i++) await Promise.resolve();\n"
                "process.stdout.write(JSON.stringify({ sameView: feed.turns.get('T1') === view, domReady: feed.domReady }));\n"
            ),
        )

    prod_fold = run_folded_epoch(STATIC_URI.rstrip("/"))
    assert prod_fold == {"sameView": True, "domReady": True}
    mut_fold = run_folded_epoch(mut_z9c.as_uri().rstrip("/"))
    assert mut_fold["sameView"] is False


def _collect_wave(fn, tmp_path: Path) -> dict[str, Any]:
    cap: dict[str, Any] = {}
    orig_bfs = _run_real_bfs
    orig_assert = _assert_mutants_killed

    def fake_bfs(variants, profile="core", depth=6):
        cap["variants"] = list(variants)
        cap["profile"] = profile
        cap["depth"] = depth
        return [
            {
                "label": label,
                "states": 1000,
                "nonViolatingStates": 1000,
                "transitions": 1000,
                "violatingStates": 0 if label == "production" else 1,
                "shortestCounterexample": None if label == "production" else {"violation": ""},
            }
            for label, _uri in variants
        ]

    def fake_assert(_by_label, expected):
        cap["expected"] = list(expected)

    globals()["_run_real_bfs"] = fake_bfs
    globals()["_assert_mutants_killed"] = fake_assert
    try:
        fn(tmp_path)
    finally:
        globals()["_run_real_bfs"] = orig_bfs
        globals()["_assert_mutants_killed"] = orig_assert
    return cap


def _run_combined_waves(
    tmp_path: Path,
    waves: tuple[Any, ...],
    profile: str,
    depth: int,
) -> None:
    variants: list[tuple[str, str]] = [("production", STATIC_URI.rstrip("/"))]
    expected: list[tuple[str, tuple[str, ...]]] = []
    for fn in waves:
        cap = _collect_wave(fn, tmp_path)
        variants.extend((lbl, uri) for lbl, uri in cap["variants"] if lbl != "production")
        expected.extend(cap["expected"])
    # Progressive depth escalation (4 -> 5 -> ... -> depth): shallow runs are
    # an order of magnitude cheaper, and only surviving mutants get deeper.
    by_label: dict[str, dict[str, Any]] = {}
    active = list(variants)
    levels = list(range(4, depth + 1)) or [depth]
    for lvl in levels:
        results = _run_real_bfs(active, profile=profile, depth=lvl)
        for r in results:
            if (
                r["label"] == "production"
                or r["label"] not in by_label
                or by_label[r["label"]]["violatingStates"] == 0
            ):
                by_label[r["label"]] = r
        if lvl == levels[-1]:
            break
        active = [
            ("production", STATIC_URI.rstrip("/")),
            *[
                (label, uri)
                for label, uri in active
                if label != "production"
                and by_label.get(label, {}).get("violatingStates", 0) == 0
            ],
        ]
        if len(active) <= 1:
            break
    assert by_label["production"]["violatingStates"] == 0, by_label["production"][
        "shortestCounterexample"
    ]
    _assert_mutants_killed(by_label, tuple(expected))


def test_real_modules_bfs_core_mutants_killed(tmp_path: Path) -> None:
    _run_combined_waves(
        tmp_path, (_wave_zero, _wave_conv, _wave_r4), profile="core", depth=6
    )


def test_real_modules_bfs_extended_wave_a_mutants_killed(tmp_path: Path) -> None:
    _run_combined_waves(
        tmp_path, (_wave_r5, _wave_r6), profile="extended", depth=6
    )


def test_real_modules_bfs_extended_wave_b_mutants_killed(tmp_path: Path) -> None:
    _run_combined_waves(
        tmp_path, (_wave_r7, _wave_r8, _wave_r9), profile="extended", depth=6
    )


def _run_nav_script(static_uri: str, script: str) -> Any:
    """Run the nav harness against production or a mutated static copy."""
    from tests.support import STATIC_URI as PROD_STATIC
    from tests.support import run_web_module
    from tests.test_web_prompt_nav_sync import _HARNESS

    # _HARNESS embeds STATIC_URI (which already ends with '/'), so the swap
    # target must keep exactly one trailing slash.
    base = static_uri.rstrip("/") + "/"
    return run_web_module(_HARNESS.replace(PROD_STATIC, base) + script)


def test_paginated_tail_refresh_keeps_load_more_frontier(tmp_path: Path) -> None:
    """Mutant S: a tail snapshot claiming there is nothing more to load must
    not drop the earlier-pages frontier of an already-paginated feed."""
    script = """
const w = makeWorld();
await openClean(w);
const earlier = {
  task_id: 'OLD0', session_id: 'S_main', specialist: 'main', kind: 'ingress',
  status: 'done', prompt: '更早的一页', sender: 'user', sender_specialist: '',
  created_at: '2026-12-16T15:00:00Z', first_seq: 1, last_seq: 5,
};
w.feed.applyHistory([earlier], [], {
  prepend: true, hasMoreTurns: true, epoch: 'ep1', latestSeq: 200,
  baseSeq: 200, historicalOnly: true,
  onLoadEarlier: (tid) => w.nav.loadEarlier(tid),
});
const before = Boolean(w.feed.loadMoreBtn);
w.feed.applyHistory(HIST.turns, [], {
  hasMoreTurns: false, epoch: 'ep1', latestSeq: 240, baseSeq: 200,
  historicalOnly: true,
  onLoadEarlier: (tid) => w.nav.loadEarlier(tid),
});
process.stdout.write(JSON.stringify({
  before,
  after: Boolean(w.feed.loadMoreBtn),
  hasOld: w.feed.turns.has('OLD0'),
}));
"""
    prod = _run_nav_script(STATIC_URI, script)
    assert prod["before"] is True
    assert prod["after"] is True, prod
    assert prod["hasOld"] is True, prod

    mut = _copy_static(tmp_path / "mut_s_pag")
    _replace_once(
        mut / "turns.js",
        "    const keepPagination = !meta.prepend && this.hasEarlierThanSnapshot(turns);",
        "    const keepPagination = false;",
    )
    broken = _run_nav_script(mut.as_uri(), script)
    assert broken["after"] is False, broken
