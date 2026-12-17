"""Wave 4 formal BFS + regression tests for N5–N7 (HCI Wave 2).

N5: Card-wide orchestration overview, cross-tab board filter, plain-Chinese
    agent status, and cost-tiered OS notifications (orchestration_state.js).
N6: Connection banner / URL location consistency (connection_state.js).
N7: Touch affordance: zero invisible hit targets, >=44px targets, >=12px stop
    gap, >=4.5:1 action contrast, <=2 taps to any specialist.

Every BFS drives the exact production ES modules under src/nika/web/static/.
"""
from __future__ import annotations

import json
import subprocess
from typing import Any

from tests.support import STATIC_URI, run_web_module

_BFS_HELPER = """
export function bfsExplore({ init, events, step, keyOf, check, maxStates = 40000 }) {
  const startKey = keyOf(init);
  const initErr = check(init, null);
  if (initErr) {
    return { states: 1, transitions: 0, truncated: false, violation: { invariant: initErr, trace: [] } };
  }
  const seen = new Map([[startKey, init]]);
  const queue = [{ state: init, trace: [] }];
  let head = 0;
  let transitions = 0;
  while (head < queue.length && seen.size < maxStates) {
    const cur = queue[head++];
    for (const ev of events(cur.state)) {
      const next = step(cur.state, ev);
      transitions++;
      const bad = check(next, ev);
      const trace = [...cur.trace, ev.label];
      if (bad) {
        return { states: seen.size, transitions, truncated: false, violation: { invariant: bad, trace } };
      }
      const k = keyOf(next);
      if (!seen.has(k)) {
        seen.set(k, next);
        queue.push({ state: next, trace });
      }
    }
  }
  return { states: seen.size, transitions, truncated: head < queue.length && seen.size >= maxStates, violation: null };
}
"""


def _node_json(script: str, timeout: int = 60) -> Any:
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


# ---------------------------------------------------------------------------
# N5 — Orchestration overview + perspective filter + agent labels + notify tier
# ---------------------------------------------------------------------------


def test_n5_orchestration_bfs_zero_violations_and_mutants() -> None:
    script = f"""
import {{
  createOrchestrationState,
  stepOrchestration,
  summarizeBoardTasks,
  describeAgentTab,
  pickAgentTabStatus,
}} from '{STATIC_URI}orchestration_state.js';
{_BFS_HELPER}

const TASKS = [
  {{ taskId: 't1', specialist: 'coder', senderSpecialist: 'main' }},
  {{ taskId: 't2', specialist: 'eval', senderSpecialist: 'coder' }},
];
const STATUSES = ['running', 'queued', 'need_decision', 'done', 'blocked', 'failed', 'stopped'];
let init = createOrchestrationState();
for (const t of TASKS) {{
  init = stepOrchestration(init, {{ type: 'task_status', ...t, status: 'running' }});
}}
const EVENTS = [
  ...TASKS.flatMap((t) => STATUSES.map((st) => ({{
    type: 'task_status', ...t, status: st, label: t.taskId + ':' + st,
  }}))),
  ...['main', 'coder', 'eval', 'doc_research'].map((a) => ({{ type: 'switch_tab', agent: a, label: 'tab(' + a + ')' }})),
  {{ type: 'set_background', value: true, label: 'bg_on' }},
  {{ type: 'set_background', value: false, label: 'bg_off' }},
];
function run(opts) {{
  return bfsExplore({{
    init,
    events: (s) => EVENTS.filter((e) => e.type !== 'task_status' || s.tasks[e.taskId]?.status !== e.status),
    step: (before, ev) => {{
      const next = stepOrchestration(before, ev, opts);
      // INV-N5-3: Background blocked / need_decision MUST immediately emit an urgent notification
      // carrying card title + specialist + reason (unless already notified for that task+status).
      if (ev.type === 'task_status' && before.background && before.tasks[ev.taskId]?.status !== ev.status) {{
        if (ev.status === 'blocked' || ev.status === 'need_decision' || ev.status === 'failed') {{
          const hit = next.lastIntents.find((i) =>
            i.threadKey === 'web:hci' && i.taskId === ev.taskId &&
            (i.kind === ev.status) && i.level === 'urgent' &&
            i.title.includes('HCI 优化') && i.title.includes(ev.specialist) && Boolean(i.body));
          if (!hit) return {{ ...next, __bad: ev.status === 'failed' ? 'N5_7_FAILED_NOT_URGENT' : 'N5_3_MISSING_URGENT_ALERT' }};
        }}
      }}
      return next;
    }},
    keyOf: (s) => JSON.stringify([
      Object.entries(s.tasks).map(([k, v]) => [k, v.status]).sort(),
      s.activeAgent, s.background,
      Object.keys(s.notifications).sort().map((k) => [k, s.notifications[k].kind]),
    ]),
    maxStates: 60000,
    check: (s) => {{
      if (s.__bad) return s.__bad;
      const sum = summarizeBoardTasks(Object.values(s.tasks), s.activeAgent, opts);
      // INV-N5-1: Agent X sees tasks sent TO X or BY X; main sees all card tasks.
      for (const t of Object.values(s.tasks)) {{
        const expected = s.activeAgent === 'main' || t.specialist === s.activeAgent || t.senderSpecialist === s.activeAgent;
        const visible = sum.visibleTasks.some((v) => v.taskId === t.taskId);
        if (visible !== expected) return 'N5_1_PERSPECTIVE_FILTER_WRONG';
      }}
      // INV-N5-2: AgentBar status is plain Chinese, not bare symbols; error/blocked/waiting have distinct marks.
      for (const st of ['need_decision', 'blocked', 'failed', 'busy', 'queued']) {{
        const d = describeAgentTab({{ specialist: 'coder', status: st, localQueuedCount: st === 'queued' ? 2 : 0, runningPreview: st === 'queued' ? '修复登录接口' : '' }}, opts);
        if (!d.shortLabel || !/[\\u4e00-\\u9fa5]/.test(d.shortLabel)) return 'N5_2_BARE_SYMBOL_TAB';
        if (d.shortLabel.length > 14) return 'N5_2_TAB_LABEL_TOO_LONG';
      }}
      const marks = ['need_decision', 'blocked', 'failed'].map((st) => describeAgentTab({{ specialist: 'coder', status: st }}, opts).mark);
      if (new Set(marks).size !== 3 || marks.includes('!')) return 'N5_2_MARK_NOT_DISTINCT';
      // INV-N5-4: Same-card routine done notifications are aggregated into ONE active notification tag.
      const doneKeys = Object.keys(s.notifications).filter((k) => s.notifications[k].kind === 'done');
      if (doneKeys.length > 1) return 'N5_4_DONE_NOTIFICATION_STORM';
      if (s.background && Object.keys(s.notifications).some((k) => k.startsWith('nika-done-')) && !s.notifications['done:web:hci']) {{
        return 'N5_4_DONE_NOT_AGGREGATED_BY_CARD';
      }}
      // INV-N5-5: Progress conservation: sum of buckets == total tracked tasks.
      const c = summarizeBoardTasks(Object.values(s.tasks), 'main', opts).counts;
      const total = c.done + c.running + c.queued + c.waiting + c.blocked + (c.failed || 0) + (c.stopped || 0);
      if (total !== Object.keys(s.tasks).length) return 'N5_5_PROGRESS_NOT_CONSERVED';
      const statuses = Object.values(s.tasks).map((t) => t.status);
      if (statuses.includes('failed') && c.failed !== statuses.filter((st) => st === 'failed').length) return 'N5_6_FAILED_MASKED_AS_DONE';
      if (statuses.includes('stopped') && c.stopped !== statuses.filter((st) => st === 'stopped').length) return 'N5_6_STOPPED_MASKED_AS_DONE';
      for (const [tag, n] of Object.entries(s.notifications)) {{
        if (n.kind === 'need_decision' && tag !== 'decision:web:hci:' + n.taskId) return 'N5_8_DECISION_NOTIFICATION_OVERWRITTEN';
      }}
      const coderStatuses = Object.values(s.tasks).filter((t) => t.specialist === 'coder').map((t) => t.status);
      const tabSt = coderStatuses.reduce((acc, st) => pickAgentTabStatus(acc, st, opts), 'idle');
      if (coderStatuses.includes('need_decision') && (tabSt !== 'waiting' || pickAgentTabStatus(tabSt, 'done', opts) !== 'waiting')) return 'N5_9_DONE_MASKED_WAITING_TAB';
      return '';
    }},
  }});
}}
const clean = run({{}});
const mutSenderOnly = run({{ senderOnlyBoardFilter: true }});
const mutBareSymbol = run({{ symbolOnlyTabs: true }});
const mutSilentBlocked = run({{ silentBlocked: true }});
const mutDoneStorm = run({{ unaggregatedDone: true }});
const mutFailedAsDone = run({{ failedAsDone: true }});
const mutSilentFailed = run({{ silentFailed: true }});
const mutDecisionTag = run({{ cardScopedDecisionTag: true }});
const mutLastStatusWins = run({{ lastStatusWins: true }});
process.stdout.write(JSON.stringify({{ clean, mutSenderOnly, mutBareSymbol, mutSilentBlocked, mutDoneStorm, mutFailedAsDone, mutSilentFailed, mutDecisionTag, mutLastStatusWins }}));
"""
    out = _node_json(script)
    assert out["clean"]["violation"] is None, out["clean"]["violation"]
    assert out["clean"]["truncated"] is False
    assert out["clean"]["states"] >= 100
    assert out["mutSenderOnly"]["violation"]["invariant"] == "N5_1_PERSPECTIVE_FILTER_WRONG"
    assert out["mutBareSymbol"]["violation"]["invariant"] in (
        "N5_2_BARE_SYMBOL_TAB",
        "N5_2_MARK_NOT_DISTINCT",
    )
    assert out["mutSilentBlocked"]["violation"]["invariant"] == "N5_3_MISSING_URGENT_ALERT"
    assert out["mutDoneStorm"]["violation"]["invariant"] in (
        "N5_4_DONE_NOTIFICATION_STORM",
        "N5_4_DONE_NOT_AGGREGATED_BY_CARD",
    )
    assert out["mutFailedAsDone"]["violation"]["invariant"] == "N5_6_FAILED_MASKED_AS_DONE"
    assert out["mutSilentFailed"]["violation"]["invariant"] == "N5_7_FAILED_NOT_URGENT"
    assert out["mutDecisionTag"]["violation"]["invariant"] == "N5_8_DECISION_NOTIFICATION_OVERWRITTEN"
    assert out["mutLastStatusWins"]["violation"]["invariant"] == "N5_9_DONE_MASKED_WAITING_TAB"


def test_n5_dispatch_board_summary_strip_done_retention_and_agent_perspective() -> None:
    out = run_web_module(
        f"import {{ DispatchBoard }} from '{STATIC_URI}dispatch_board.js';\n"
        f"import {{ DispatchCard }} from '{STATIC_URI}dispatch_card.js';\n"
        "const board = new DispatchBoard(fakeDoc, {});\n"
        "board.applyTasks([\n"
        "  { task_id: 't_run', specialist: 'coder', sender_specialist: 'main', status: 'running', title: '写代码' },\n"
        "  { task_id: 't_q', specialist: 'eval', sender_specialist: 'main', status: 'queued', queue_position: 2, title: '跑测试' },\n"
        "  { task_id: 't_w', specialist: 'main', sender_specialist: 'main', status: 'need_decision', title: '待拍板' },\n"
        "]);\n"
        "const doneCard = new DispatchCard(fakeDoc, {});\n"
        "doneCard.update({ taskId: 't_done', specialist: 'eval', sender: 'main', status: 'done', reportStatus: 'done', summary: '修好了登录', dispatch: { goal: '修复登录', files: [] } });\n"
        "board.upsertFromCard(doneCard);\n"
        "// Refresh from HTTP open-task list must NOT wipe completed rows.\n"
        "board.applyTasks([\n"
        "  { task_id: 't_run', specialist: 'coder', sender_specialist: 'main', status: 'running', title: '写代码' },\n"
        "  { task_id: 't_q', specialist: 'eval', sender_specialist: 'main', status: 'queued', queue_position: 2, title: '跑测试' },\n"
        "  { task_id: 't_w', specialist: 'main', sender_specialist: 'main', status: 'need_decision', title: '待拍板' },\n"
        "]);\n"
        "const mainStats = board.headStats.textContent;\n"
        "const doneRetained = board.items.has('t_done');\n"
        "board.setAgent('coder');\n"
        "const coderIds = board.visibleItems().map((i) => i.task_id);\n"
        "board.setAgent('eval');\n"
        "const evalIds = board.visibleItems().map((i) => i.task_id);\n"
        "board.dispose();\n"
        "doneCard.dispose();\n"
        "process.stdout.write(JSON.stringify({ mainStats, doneRetained, coderIds, evalIds }));"
    )
    assert "✓ 1 完成" in out["mainStats"]
    assert "▶ 1 执行中" in out["mainStats"]
    assert "◷ 1 排队" in out["mainStats"]
    assert "? 1 待拍板" in out["mainStats"]
    assert out["doneRetained"] is True
    assert out["coderIds"] == ["t_run"]
    assert set(out["evalIds"]) == {"t_q", "t_done"}


def test_n5_agent_bar_chinese_labels_aria_and_more_agents_picker() -> None:
    out = run_web_module(
        f"import {{ AgentBar }} from '{STATIC_URI}agent_bar.js';\n"
        "const host = new FakeEl();\n"
        "const bar = new AgentBar(fakeDoc, host, { onFocus() {} });\n"
        "bar.load({ focus_specialist: 'main', agents: [\n"
        "  { specialist: 'main', status: 'running', session_id: 's1' },\n"
        "  { specialist: 'coder', status: 'waiting', session_id: 's2' },\n"
        "  { specialist: 'eval', status: 'queued', session_id: 's3', queue_position: 2, running_preview: '修复登录接口' },\n"
        "] });\n"
        "const coder = host.children.find((c) => c.dataset?.agent === 'coder');\n"
        "const evalBtn = host.children.find((c) => c.dataset?.agent === 'eval');\n"
        "const moreBtn = host.querySelector('.agent-bar-more');\n"
        "if (moreBtn) moreBtn.onclick();\n"
        "const sheetItems = bar.pickerSheet ? bar.pickerSheet.querySelectorAll('button').map((b) => b.textContent) : [];\n"
        "bar.dispose?.();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  coderText: coder?.textContent || '', coderAria: coder?.getAttribute?.('aria-label') || '',\n"
        "  evalText: evalBtn?.textContent || '', evalAria: evalBtn?.getAttribute?.('aria-label') || '',\n"
        "  hasMore: Boolean(moreBtn), sheetItems,\n"
        "}));"
    )
    assert "待拍板" in out["coderText"]
    assert "coder" in out["coderAria"] and "待拍板" in out["coderAria"]
    assert "排队" in out["evalText"] and "#2" in out["evalText"]
    assert out["hasMore"] is True
    assert any("doc_research" in s for s in out["sheetItems"])


def test_n5_notifications_blocked_alert_and_done_aggregation() -> None:
    out = run_web_module(
        f"import {{ createNotifyState, reduceNotifyEvent, buildNotificationCopy }} from '{STATIC_URI}notifications.js';\n"
        "let st = createNotifyState();\n"
        "const r1 = reduceNotifyEvent(st, { seq: 1, thread_key: 'web:hci', task_id: 'c1', specialist: 'coder', kind: 'final', payload: { alert_reason: 'done' } });\n"
        "const r2 = reduceNotifyEvent(r1.state, { seq: 2, thread_key: 'web:hci', task_id: 'e1', specialist: 'eval', kind: 'final', payload: { alert_reason: 'done' } });\n"
        "const r3 = reduceNotifyEvent(r2.state, { seq: 3, thread_key: 'web:hci', task_id: 'b1', specialist: 'coder', kind: 'final', payload: { alert_reason: 'blocked', text: '缺少数据库权限' } });\n"
        "const blockedCopy = buildNotificationCopy({ kind: 'blocked', specialist: 'coder', customTitle: 'HCI 优化' });\n"
        "const aggCopy = buildNotificationCopy({ kind: 'done', specialist: 'coder', customTitle: 'HCI 优化', aggregatedSpecs: ['coder', 'eval'] });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  doneTags: [...r1.intents, ...r2.intents].map((i) => i.tag),\n"
        "  blockedIntents: r3.intents.map((i) => i.kind),\n"
        "  blockedCopy, aggCopy,\n"
        "}));"
    )
    assert len(out["doneTags"]) == 2
    assert out["doneTags"][0] == out["doneTags"][1]
    assert "web:hci" in out["doneTags"][0]
    assert "blocked" in out["blockedIntents"]
    assert "HCI 优化" in out["blockedCopy"]["title"]
    assert "coder" in out["blockedCopy"]["title"]
    assert "受阻" in out["blockedCopy"]["title"] + out["blockedCopy"]["body"]
    assert "coder" in out["aggCopy"]["body"] and "eval" in out["aggCopy"]["body"]


# ---------------------------------------------------------------------------
# N6 — Connection banner + URL location resolution BFS
# ---------------------------------------------------------------------------


def test_n6_connection_and_url_bfs_zero_violations_and_mutants() -> None:
    script = f"""
import {{
  createConnectionState,
  stepConnection,
  describeConnectionUi,
  resolveThreadLocation,
}} from '{STATIC_URI}connection_state.js';
{_BFS_HELPER}

const KNOWN = ['web:t1', 'web:t2', 'web:default'];
const URL_CASES = [
  {{ hash: '', search: '', label: 'url(root)' }},
  {{ hash: '#web%3At1', search: '', label: 'url(#t1)' }},
  {{ hash: '', search: '?thread=web%3At2', label: 'url(?t2)' }},
  {{ hash: '', search: '?thread=web%3Amissing', label: 'url(?missing)' }},
  {{ hash: '#web%3Amissing', search: '', label: 'url(#missing)' }},
  {{ hash: '#web%3Amissing', search: '?thread=web%3At2', label: 'url(#missing+?t2)' }},
  {{ hash: '#web%3At1', search: '?thread=web%3At2', label: 'url(#t1+?t2)' }},
];
const EVENTS = [
  ...['live', 'connecting…', 'retry…', '连接失败'].map((st) => ({{ type: 'sse', status: st, label: 'sse(' + st + ')' }})),
  {{ type: 'tick_2s', label: 'tick_2s' }},
  {{ type: 'sse', status: 'live', now: 1000, label: 'sse(live@1000)' }},
  {{ type: 'sse', status: 'retry…', now: 1500, label: 'sse(retry@1500)' }},
  {{ type: 'tick', now: 3200, label: 'tick@3200' }},
  {{ type: 'tick', now: 3600, label: 'tick@3600' }},
  ...URL_CASES.map((u) => ({{ type: 'boot', ...u, lastThread: 'web:t1', knownThreads: KNOWN }})),
  {{ type: 'mobile_nav', page: 'chat', label: 'nav(chat)' }},
  {{ type: 'mobile_nav', page: 'sessions', label: 'nav(sessions)' }},
  {{ type: 'running', value: true, label: 'run_on' }},
  {{ type: 'running', value: false, label: 'run_off' }},
];
function run(opts) {{
  return bfsExplore({{
    init: createConnectionState(),
    events: () => EVENTS,
    step: (before, ev) => {{
      const next = stepConnection(before, ev, opts);
      if (ev.now && (before.status === 'live' || (before.durationBucket === 'short' && next.durationBucket === 'long')) && next.disconnectedAt && next.status !== 'live' && ev.now - next.disconnectedAt < 2000 && next.durationBucket === 'long') {{
        return {{ ...next, __bad: 'N6_5_FLASH_DISCONNECT_PREMATURE_BANNER' }};
      }}
      return next;
    }},
    keyOf: (s) => JSON.stringify([s.status, s.disconnectedAt, s.durationBucket, s.openThread, s.lastThread, s.notice, s.mobilePage, s.running]),
    check: (s, ev) => {{
      if (s.__bad) return s.__bad;
      const mobile = describeConnectionUi(s, {{ viewportWidth: 390, opts }});
      const desktop = describeConnectionUi(s, {{ viewportWidth: 1440, opts }});
      // INV-N6-1: Mobile chat view + disconnected >2s => banner visible on first screen.
      if (s.mobilePage === 'chat' && s.status !== 'live' && s.durationBucket === 'long' && !mobile.bannerVisible) {{
        return 'N6_1_MOBILE_DISCONNECT_INVISIBLE';
      }}
      // INV-N6-2: Status text is plain Chinese; health title is never raw JSON; running badge marks 待同步 when offline.
      for (const ui of [mobile, desktop]) {{
        if (/running|ready|queued/.test(ui.healthText)) return 'N6_2_MIXED_ENGLISH_HEALTH';
        if (ui.healthTitle.trim().startsWith('{{')) return 'N6_2_RAW_JSON_TOOLTIP';
        if (ui.connStateText.includes('connecting') || ui.connStateText.includes('retry')) return 'N6_2_MIXED_ENGLISH_CONN';
      }}
      if (s.status !== 'live' && s.durationBucket === 'long' && s.running && !mobile.runningSuffix.includes('待同步')) {{
        return 'N6_2_MISSING_UNSYNCED_BADGE';
      }}
      // INV-N6-3 & N6-4: Explicit URL location lands on the requested thread, or visibly notifies when missing.
      if (ev && ev.type === 'boot') {{
        const q = new URLSearchParams(ev.search).get('thread') || '';
        const h = ev.hash ? decodeURIComponent(ev.hash.slice(1)) : '';
        const req = h || q;
        if (req && KNOWN.includes(req)) {{
          if (s.openThread !== req || s.notice) return 'N6_3_URL_TARGET_NOT_OPENED';
        }}
        if (req && !KNOWN.includes(req)) {{
          if (!s.notice.includes('未找到')) return 'N6_4_MISSING_THREAD_SILENT';
          if (s.openThread !== 'web:t1') return 'N6_4_MISSING_THREAD_WRONG_FALLBACK';
        }}
        if (!req && s.openThread !== 'web:t1') return 'N6_3_ROOT_NOT_LAST_THREAD';
      }}
      return '';
    }},
  }});
}}
const clean = run({{}});
const mutNoBanner = run({{ noMobileBanner: true }});
const mutIgnoreQuery = run({{ ignoreQueryThread: true }});
const mutSilentMissing = run({{ silentMissingThread: true }});
const mutSkipHashCheck = run({{ skipKnownThreadCheck: true }});
const mutInstantBanner = run({{ instantOfflineBanner: true }});
process.stdout.write(JSON.stringify({{ clean, mutNoBanner, mutIgnoreQuery, mutSilentMissing, mutSkipHashCheck, mutInstantBanner }}));
"""
    out = _node_json(script)
    assert out["clean"]["violation"] is None, out["clean"]["violation"]
    assert out["clean"]["truncated"] is False
    assert out["clean"]["states"] >= 40
    assert out["mutNoBanner"]["violation"]["invariant"] == "N6_1_MOBILE_DISCONNECT_INVISIBLE"
    assert out["mutIgnoreQuery"]["violation"]["invariant"] in (
        "N6_3_URL_TARGET_NOT_OPENED",
        "N6_4_MISSING_THREAD_SILENT",
    )
    assert out["mutSilentMissing"]["violation"]["invariant"] == "N6_4_MISSING_THREAD_SILENT"
    assert out["mutSkipHashCheck"]["violation"]["invariant"] == "N6_4_MISSING_THREAD_SILENT"
    assert out["mutInstantBanner"]["violation"]["invariant"] == "N6_5_FLASH_DISCONNECT_PREMATURE_BANNER"


# ---------------------------------------------------------------------------
# N7 — Touch picker reachability (<=2 taps) BFS
# ---------------------------------------------------------------------------


def test_n7_touch_agent_picker_bfs_two_taps_reachability_and_mutant() -> None:
    script = f"""
import {{ createTouchPickerState, stepTouchPicker }} from '{STATIC_URI}orchestration_state.js';
{_BFS_HELPER}

const EVENTS = [
  {{ type: 'tap_more_agents', label: 'tap(更多分身)' }},
  {{ type: 'pick_agent', specialist: 'eval', label: 'tap(eval)' }},
  {{ type: 'close_sheet', label: 'tap(关闭)' }},
];
function run(opts) {{
  return bfsExplore({{
    init: createTouchPickerState(),
    events: () => EVENTS,
    step: (s, ev) => stepTouchPicker(s, ev, opts),
    keyOf: (s) => JSON.stringify(s),
    check: (s, ev) => {{
      // INV-N7-4: After opening picker (1 tap) and tapping an inactive specialist (2nd tap),
      // focus and mobile chat view must land on that specialist.
      if (ev && ev.type === 'pick_agent' && s.reachedViaPicker) {{
        if (s.focus !== 'eval' || !s.activeAgents.includes('eval') || s.mobilePage !== 'chat') {{
          return 'N7_4_PICKER_DID_NOT_ACTIVATE_AGENT';
        }}
      }}
      return '';
    }},
  }});
}}
const clean = run({{}});
const reachable = run({{}});
// Mutant: hide the mobile '＋' entry so inactive agents cannot be reached.
const mutHiddenEntry = (() => {{
  let s = createTouchPickerState();
  s = stepTouchPicker(s, {{ type: 'tap_more_agents' }}, {{ hideMoreButton: true }});
  s = stepTouchPicker(s, {{ type: 'pick_agent', specialist: 'eval' }}, {{ hideMoreButton: true }});
  return {{ reachedEval: s.focus === 'eval', sheetOpen: s.sheetOpen }};
}})();
process.stdout.write(JSON.stringify({{
  clean, states: reachable.states, transitions: reachable.transitions, mutHiddenEntry,
}}));
"""
    out = _node_json(script)
    assert out["clean"]["violation"] is None, out["clean"]["violation"]
    assert out["clean"]["truncated"] is False
    assert out["mutHiddenEntry"]["reachedEval"] is False


# ---------------------------------------------------------------------------
# Round 2.1 regression tests (eval P1s + blind review)
# ---------------------------------------------------------------------------


def test_n5_round21_failed_and_stopped_buckets_and_failed_urgent_alert() -> None:
    out = run_web_module(
        f"import {{ summarizeBoardTasks, createOrchestrationState, stepOrchestration }} from '{STATIC_URI}orchestration_state.js';\n"
        "const sum = summarizeBoardTasks([\n"
        "  { task_id: 'f1', specialist: 'coder', status: 'failed' },\n"
        "  { task_id: 'f2', specialist: 'eval', status: 'failed' },\n"
        "  { task_id: 'f3', specialist: 'main', status: 'failed' },\n"
        "  { task_id: 's1', specialist: 'coder', status: 'stopped' },\n"
        "  { task_id: 'd1', specialist: 'coder', status: 'done' },\n"
        "], 'main');\n"
        "let st = createOrchestrationState({ threadKey: 'web:t1', threadTitle: 'HCI' });\n"
        "st = stepOrchestration(st, { type: 'set_background', value: true });\n"
        "st = stepOrchestration(st, { type: 'task_status', taskId: 'f1', specialist: 'coder', status: 'running' });\n"
        "st = stepOrchestration(st, { type: 'task_status', taskId: 'f1', specialist: 'coder', status: 'failed' });\n"
        "process.stdout.write(JSON.stringify({ counts: sum.counts, text: sum.summaryText, intents: st.lastIntents }));"
    )
    assert out["counts"]["failed"] == 3
    assert out["counts"]["stopped"] == 1
    assert out["counts"]["done"] == 1
    assert "✗ 3 失败" in out["text"]
    assert "✓ 1 完成" in out["text"]
    assert any(i["kind"] == "failed" and i["level"] == "urgent" for i in out["intents"])


def test_n5_round21_multi_specialist_decision_notifications_and_done_window() -> None:
    out = run_web_module(
        f"import {{ createNotifyState, reduceNotifyEvent, NotificationController }} from '{STATIC_URI}notifications.js';\n"
        "let st = createNotifyState();\n"
        "const r1 = reduceNotifyEvent(st, { seq: 1, thread_key: 'web:t1', task_id: 'c1', specialist: 'coder', kind: 'need_decision', payload: { approval_id: 'a1' } });\n"
        "const r2 = reduceNotifyEvent(r1.state, { seq: 2, thread_key: 'web:t1', task_id: 'e1', specialist: 'eval', kind: 'need_decision', payload: { approval_id: 'a2' } });\n"
        "const r3 = reduceNotifyEvent(r2.state, { seq: 3, thread_key: 'web:t1', task_id: 'c1', specialist: 'coder', kind: 'final', payload: { alert_reason: 'need_decision', approval_id: 'a1' } });\n"
        "const r4 = reduceNotifyEvent(r3.state, { seq: 4, thread_key: 'web:t1', task_id: 'f1', specialist: 'coder', kind: 'final', payload: { alert_reason: 'failed' } });\n"
        "let now = 1000000;\n"
        "const shown = [];\n"
        "const ctrl = new NotificationController({\n"
        "  doc: fakeDoc, win: { Notification: function (title, opts) { shown.push({ title, body: opts.body }); }, localStorage: { getItem: () => '1' } },\n"
        "  getCurrentThread: () => 'web:other',\n"
        "});\n"
        "ctrl.win.Notification.permission = 'granted';\n"
        "ctrl.isFocused = () => false;\n"
        "ctrl.hasPeerFocus = () => false;\n"
        "const origNow = Date.now;\n"
        "Date.now = () => now;\n"
        "ctrl.maybeNotify({ threadKey: 'web:t1', kind: 'done', specialist: 'coder' });\n"
        "now += 60 * 1000;\n"
        "ctrl.maybeNotify({ threadKey: 'web:t1', kind: 'done', specialist: 'eval' });\n"
        "now += 11 * 60 * 1000;\n"
        "ctrl.maybeNotify({ threadKey: 'web:t1', kind: 'done', specialist: 'top_talent' });\n"
        "now += 60 * 1000;\n"
        "ctrl.maybeNotify({ threadKey: 'web:t1', kind: 'done', specialist: 'main' });\n"
        "Date.now = origNow;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  i1: r1.intents, i2: r2.intents, i3: r3.intents, i4: r4.intents, shown,\n"
        "}));"
    )
    assert len(out["i1"]) == 1 and len(out["i2"]) == 1
    assert out["i1"][0]["tag"] != out["i2"][0]["tag"]
    assert out["i3"] == []
    assert any(i["kind"] == "error" for i in out["i4"])
    assert "coder" in out["shown"][1]["body"] and "eval" in out["shown"][1]["body"]
    assert "coder" not in out["shown"][3]["body"] and "eval" not in out["shown"][3]["body"]
    assert "top_talent" in out["shown"][3]["body"]


def test_n5_round21_board_empty_tab_summary_retry_and_stale_guard() -> None:
    out = run_web_module(
        f"import {{ DispatchBoard }} from '{STATIC_URI}dispatch_board.js';\n"
        "const board = new DispatchBoard(fakeDoc, {});\n"
        "board.applyTasks([\n"
        "  { task_id: 't_run', specialist: 'coder', sender_specialist: 'main', status: 'running', title: '写代码' },\n"
        "  { task_id: 't_wait', specialist: 'eval', sender_specialist: 'main', status: 'need_decision', title: '待拍板' },\n"
        "]);\n"
        "board.setAgent('doc_research');\n"
        "const hiddenOnEmptyAgent = board.root.classList.contains('hidden');\n"
        "const headOnEmptyAgent = board.headStats.textContent;\n"
        "const emptyEl = board.listEl.querySelector('.dispatch-board-empty');\n"
        "const emptyText = emptyEl?.textContent || '';\n"
        "board.setAgent('main');\n"
        "board.upsert({ task_id: 't_retry', specialist: 'coder', status: 'blocked', updated_at: '2026-01-01T00:00:01Z' });\n"
        "board.applyTasks([{ task_id: 't_retry', specialist: 'coder', status: 'running', updated_at: '2026-01-01T00:00:02Z' }]);\n"
        "const statusAfterRetry = board.items.get('t_retry')?.status;\n"
        "board.upsert({ task_id: 't_retry', specialist: 'coder', status: 'done', updated_at: '2026-01-01T00:00:10Z' });\n"
        "board.upsert({ task_id: 't_retry', specialist: 'coder', status: 'running', updated_at: '2026-01-01T00:00:05Z' });\n"
        "const statusAfterStaleEvent = board.items.get('t_retry')?.status;\n"
        "for (let i = 0; i < 30; i++) {\n"
        "  board.upsert({ task_id: 'old_' + i, specialist: 'coder', status: 'done', updated_at: '2026-01-01T00:01:' + String(i).padStart(2, '0') + 'Z' });\n"
        "}\n"
        "const settledCount = [...board.items.values()].filter((i) => i.status === 'done').length;\n"
        "board.reset();\n"
        "const itemsAfterReset = board.items.size;\n"
        "board.dispose();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  hiddenOnEmptyAgent, headOnEmptyAgent, hasEmpty: Boolean(emptyEl),\n"
        "  emptyText, statusAfterRetry, statusAfterStaleEvent,\n"
        "  settledCount, itemsAfterReset,\n"
        "}));"
    )
    assert out["hiddenOnEmptyAgent"] is False
    assert "▶ 1 执行中" in out["headOnEmptyAgent"]
    assert out["hasEmpty"] is True
    assert "暂无" in out["emptyText"]
    assert out["statusAfterRetry"] == "running"
    assert out["statusAfterStaleEvent"] == "done"
    assert 0 < out["settledCount"] <= 20
    assert out["itemsAfterReset"] == 0


def test_n5_round21_agent_bar_waiting_beats_late_done() -> None:
    out = run_web_module(
        f"import {{ AgentBar }} from '{STATIC_URI}agent_bar.js';\n"
        "const host = new FakeEl();\n"
        "const bar = new AgentBar(fakeDoc, host, { onFocus() {} });\n"
        "bar.load({ focus_specialist: 'main', thread_key: 'web:t1', agents: [\n"
        "  { specialist: 'eval', status: 'need_decision', task_id: 'e1', session_id: 's1' },\n"
        "  { specialist: 'eval', status: 'done', task_id: 'e2', session_id: 's1' },\n"
        "] });\n"
        "const afterLoad = bar.agents.get('eval');\n"
        "bar.load({ focus_specialist: 'main', thread_key: 'web:t1', agents: [\n"
        "  { specialist: 'eval', status: 'done', task_id: 'e2', session_id: 's1' },\n"
        "  { specialist: 'eval', status: 'need_decision', task_id: 'e1', session_id: 's1' },\n"
        "] });\n"
        "const afterReverseLoad = bar.agents.get('eval');\n"
        "bar.applyEvent({ kind: 'need_decision', thread_key: 'web:t1', task_id: 'e1', specialist: 'eval', seq: 10, payload: { approval_id: 'a1' } });\n"
        "bar.applyEvent({ kind: 'final', thread_key: 'web:t1', task_id: 'e2', specialist: 'eval', seq: 11, payload: { alert_reason: 'done' } });\n"
        "const afterLiveDone = bar.agents.get('eval');\n"
        "bar.dispose?.();\n"
        "process.stdout.write(JSON.stringify({ afterLoad, afterReverseLoad, afterLiveDone }));"
    )
    assert out["afterLoad"] == "waiting"
    assert out["afterReverseLoad"] == "waiting"
    assert out["afterLiveDone"] == "waiting"


def test_n6_round21_hash_missing_validation_and_disconnect_edge_clock() -> None:
    out = run_web_module(
        f"import {{ resolveThreadLocation, createConnectionState, stepConnection, describeConnectionUi }} from '{STATIC_URI}connection_state.js';\n"
        f"import {{ threadFromHash }} from '{STATIC_URI}controls.js';\n"
        "globalThis.location = { hash: '#web%3Anonexistent', search: '' };\n"
        "const loc = resolveThreadLocation({ hash: '#web%3Anonexistent', search: '', lastThread: 'web:t1', knownThreads: ['web:t1'] });\n"
        "const fromHash = threadFromHash(['web:t1'], 'web:t1');\n"
        "const fromHashNotice = globalThis.__lastRouteNotice || '';\n"
        "let s = createConnectionState();\n"
        "s = stepConnection(s, { type: 'running', value: true });\n"
        "s = stepConnection(s, { type: 'sse', status: 'live', now: 1000 });\n"
        "s = stepConnection(s, { type: 'sse', status: 'retry…', now: 1500 });\n"
        "const discAt = s.disconnectedAt;\n"
        "s = stepConnection(s, { type: 'tick', now: 3400 });\n"
        "const bucketAt1900 = s.durationBucket;\n"
        "s = stepConnection(s, { type: 'sse', status: 'retry…', now: 3550 });\n"
        "const bucketAt2050 = s.durationBucket;\n"
        "const suffix = describeConnectionUi(s).runningSuffix;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  loc, fromHash, fromHashNotice, discAt, bucketAt1900, bucketAt2050, suffix,\n"
        "}));"
    )
    assert out["loc"]["found"] is False
    assert out["loc"]["openThread"] == "web:t1"
    assert "未找到指定会话" in out["loc"]["notice"]
    assert out["fromHash"] == "web:t1"
    assert "未找到指定会话" in out["fromHashNotice"]
    assert out["discAt"] == 1500
    assert out["bucketAt1900"] == "short"
    assert out["bucketAt2050"] == "long"
    assert "待同步" in out["suffix"]


def test_n5_round21_board_retry_empty_tab_and_stale_bfs() -> None:
    out = run_web_module(
        f"import {{ DispatchBoard }} from '{STATIC_URI}dispatch_board.js';\n"
        + _BFS_HELPER
        + """
const EVENTS = [
  { label: 'block@2', run: (b) => b.upsert({ task_id: 't1', specialist: 'coder', status: 'blocked', updated_at: '2026-01-01T00:00:02Z' }) },
  { label: 'retry@3', run: (b) => b.applyTasks([{ task_id: 't1', specialist: 'coder', status: 'running', updated_at: '2026-01-01T00:00:03Z' }]) },
  { label: 'done@10', run: (b) => b.upsert({ task_id: 't1', specialist: 'coder', status: 'done', updated_at: '2026-01-01T00:00:10Z' }) },
  { label: 'stale_run@5', run: (b) => b.upsert({ task_id: 't1', specialist: 'coder', status: 'running', updated_at: '2026-01-01T00:00:05Z' }) },
  { label: 'tab(doc_research)', run: (b) => b.setAgent('doc_research') },
  { label: 'tab(coder)', run: (b) => b.setAgent('coder') },
];
function replay(labels) {
  const b = new DispatchBoard(fakeDoc, {});
  b.upsert({ task_id: 't1', specialist: 'coder', status: 'running', updated_at: '2026-01-01T00:00:01Z' });
  for (const l of labels) EVENTS.find((e) => e.label === l).run(b);
  return b;
}
const init = { trace: [], status: 'running', agent: '' };
const res = bfsExplore({
  init,
  events: () => EVENTS,
  step: (s, ev) => {
    const trace = [...s.trace, ev.label];
    const b = replay(trace);
    const n = { trace, status: b.items.get('t1')?.status || '', agent: b.activeAgent };
    let bad = '';
    if (b.items.size > 0 && b.root.classList.contains('hidden')) bad = 'B1_EMPTY_TAB_HIDES_BOARD';
    if (!bad && b.items.size > 0 && !b.headStats.textContent) bad = 'B1_EMPTY_SUMMARY_HEAD';
    if (!bad && ev.label === 'retry@3' && s.status === 'blocked' && n.status !== 'running') bad = 'B2_RETRY_BLOCKED';
    if (!bad && ev.label === 'stale_run@5' && s.status === 'done' && n.status !== 'done') bad = 'B3_STALE_RESURRECTED';
    b.dispose();
    return bad ? { ...n, __bad: bad } : n;
  },
  keyOf: (s) => JSON.stringify([s.status, s.agent, s.trace.slice(-1)]),
  check: (s) => s.__bad || '',
});
process.stdout.write(JSON.stringify(res));
"""
    )
    assert out["violation"] is None, out["violation"]
    assert out["truncated"] is False
    assert out["states"] >= 4


def test_n5_round21_board_title_strips_message_context_envelope() -> None:
    from nika.runtime.dispatch_view import _board_title

    raw = (
        "[RuntimeContext: role=coder | source=web]\n"
        "[MessageContext]\nfrom: main（分身协作 · Web 会话「HCI」）\n"
        "reply_to: 做完这一条后调用 report_task 交回。\n"
        "queue: 当前无排队，处理完这一条即可回复。\n\n"
        "修复审批队列覆盖问题\n\n[Acceptance]\n测试全绿"
    )
    backend_title = _board_title(raw)
    assert "[MessageContext]" not in backend_title
    assert "[RuntimeContext" not in backend_title
    assert backend_title.startswith("修复审批队列覆盖问题")

    out = run_web_module(
        f"import {{ DispatchBoard }} from '{STATIC_URI}dispatch_board.js';\n"
        f"const title = {json.dumps(raw)};\n"
        "const board = new DispatchBoard(fakeDoc, {});\n"
        "board.applyTasks([{ task_id: 't_env', specialist: 'coder', status: 'running', title }]);\n"
        "const shown = board.rows.get('t_env')?.title.textContent || '';\n"
        "board.dispose();\n"
        "process.stdout.write(JSON.stringify({ shown }));"
    )
    assert "[MessageContext]" not in out["shown"]
    assert out["shown"].startswith("修复审批队列覆盖问题")


# ---------------------------------------------------------------------------
# Round 2.2 final convergence: DB card-agent status priority + touch targets
# ---------------------------------------------------------------------------


async def test_n5_round22_card_agents_prioritize_waiting_and_blocked_over_queued(
    tmp_path,
) -> None:
    from nika.contracts import ReportStatus, TaskKind, TaskStatus
    from nika.runtime.dispatch_view import build_card_agents
    from nika.storage.ledger_records import ChildTaskSpec
    from tests.support import scheduler_stack

    async with scheduler_stack(tmp_path) as st:
        tk = "web:round22_prio"
        await st.ledger.ensure_thread(thread_key=tk, source="web")
        root = await st.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None, origin_event_id="ev_r", origin_call_id=None,
                thread_key=tk, kind=TaskKind.INGRESS, specialist="main", depth=0, prompt="root",
            )
        )
        await st.ledger.mark_task_running(root.task_id)
        task_a = await st.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=root.task_id, origin_event_id="ev_a", origin_call_id="c_a",
                thread_key=tk, kind=TaskKind.DISPATCH, specialist="eval", depth=0, prompt="任务A 待拍板",
            )
        )
        await st.ledger.mark_task_running(task_a.task_id)
        await st.ledger.record_report(task_a.task_id, ReportStatus.NEED_DECISION, "请拍板")
        await st.ledger.set_task_status(task_a.task_id, TaskStatus.NEED_DECISION)
        # Newer dispatch B on the SAME specialist is queued behind A.
        task_b = await st.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=root.task_id, origin_event_id="ev_b", origin_call_id="c_b",
                thread_key=tk, kind=TaskKind.DISPATCH, specialist="eval", depth=0, prompt="任务B 排队",
            )
        )
        agents_raw = {str(t.specialist): t for t in await st.ledger.get_card_agents(tk)}
        assert agents_raw["eval"].status == TaskStatus.NEED_DECISION
        payload = {a["specialist"]: a for a in await build_card_agents(st.ledger, tk, focus="main")}
        assert payload["eval"]["status"] == "need_decision"
        assert payload["eval"].get("local_queued_count", 0) >= 1
        assert task_b.task_id != payload["eval"]["task_id"]

        # After A is decided and finishes, B (queued) becomes the active status;
        # once B runs, running > done.
        await st.ledger.record_report(task_a.task_id, ReportStatus.DONE, "已拍板完成")
        await st.ledger.settle_delivered(task_a.task_id, "fm_a", "ok")
        payload2 = {a["specialist"]: a for a in await build_card_agents(st.ledger, tk, focus="main")}
        assert payload2["eval"]["status"] == "queued"
        await st.ledger.mark_task_running(task_b.task_id)
        await st.ledger.set_task_status(task_b.task_id, TaskStatus.BLOCKED)
        payload3 = {a["specialist"]: a for a in await build_card_agents(st.ledger, tk, focus="main")}
        assert payload3["eval"]["status"] == "blocked"


def test_n5_round22_agent_bar_keeps_waiting_when_new_dispatch_queued_live() -> None:
    out = run_web_module(
        f"import {{ AgentBar }} from '{STATIC_URI}agent_bar.js';\n"
        "const host = new FakeEl();\n"
        "const bar = new AgentBar(fakeDoc, host, { onFocus() {} });\n"
        "bar.load({ focus_specialist: 'main', thread_key: 'web:t1', agents: [\n"
        "  { specialist: 'eval', status: 'need_decision', task_id: 'tA', session_id: 's1' },\n"
        "] });\n"
        "bar.applyEvent({ kind: 'task_started', thread_key: 'web:t1', task_id: 'tB', specialist: 'eval', seq: 2, payload: { kind: 'dispatch', status: 'queued' } });\n"
        "bar.applySync({ state: 'queued', queue_position: 1 }, { thread_key: 'web:t1', task_id: 'tB', specialist: 'eval', seq: 3 });\n"
        "const st = bar.agents.get('eval');\n"
        "const btn = host.children.find((c) => c.dataset?.agent === 'eval');\n"
        "bar.dispose?.();\n"
        "process.stdout.write(JSON.stringify({ st, label: btn?.textContent || '' }));"
    )
    assert out["st"] == "waiting"
    assert "待拍板" in out["label"]


def test_n5_board_popover_state_machine_bfs() -> None:
    """BFS over capsule/popover/settled-toggle events vs a reference model:
    - popover starts closed; settled section starts collapsed
    - streaming/board refreshes never reset user's open/expanded toggles
    - switching perspective or resetting the session closes the popover
    - clicking any task row closes the popover before locating the card."""
    out = run_web_module(
        f"import {{ DispatchBoard }} from '{STATIC_URI}dispatch_board.js';\n"
        + _BFS_HELPER
        + """
const SEED = [
  { task_id: 't_run', specialist: 'coder', status: 'running', title: 'run' },
  { task_id: 't_done', specialist: 'eval', status: 'done', title: 'done' },
];
const EVENTS = [
  { label: 'toggle_pop', run: (b) => b.head.onclick() },
  { label: 'toggle_settled', run: (b) => b.settledToggleEl.onclick() },
  { label: 'refresh', run: (b) => b.applyTasks(SEED) },
  { label: 'switch_eval', run: (b) => b.setAgent('eval') },
  { label: 'switch_main', run: (b) => b.setAgent('main') },
  { label: 'reset', run: (b) => b.reset() },
  { label: 'locate_active', run: (b) => b.rows.get('t_run')?.root.onclick() },
];
function replay(labels) {
  const b = new DispatchBoard(fakeDoc, {});
  b.applyTasks(SEED);
  for (const l of labels) EVENTS.find((e) => e.label === l).run(b);
  return b;
}
function stepModel(m, label) {
  const hasTasks = label === 'reset' ? false : true;
  let open = m.open;
  let settled = m.settled;
  if (label === 'toggle_pop') open = !open;
  else if (label === 'toggle_settled') { if (m.hasTasks) settled = !settled; }
  else if (label === 'switch_eval') { if (m.agent !== 'eval') { open = false; settled = false; } }
  else if (label === 'switch_main') { if (m.agent !== 'main') { open = false; settled = false; } }
  else if (label === 'reset') { open = false; settled = false; }
  else if (label === 'locate_active') { if (m.agent !== 'eval' && m.hasTasks) open = false; }
  return {
    open, settled, hasTasks,
    agent: label === 'switch_eval' ? 'eval' : label === 'switch_main' ? 'main' : label === 'reset' ? '' : m.agent,
  };
}
const res = bfsExplore({
  init: { trace: [], open: false, settled: false, hasTasks: true, agent: '' },
  events: () => EVENTS,
  step: (s, ev) => {
    const trace = [...s.trace, ev.label];
    const b = replay(trace);
    const m = stepModel(s, ev.label);
    let bad = '';
    if (b.open !== m.open) bad = 'P1_OPEN_MISMATCH';
    const panelHidden = b.popoverEl.classList.contains('hidden');
    if (!bad && panelHidden === m.open) bad = 'P2_PANEL_VISIBILITY';
    if (!bad && b.head.getAttribute('aria-expanded') !== String(m.open)) bad = 'P3_ARIA_EXPANDED';
    if (!bad && b.settledExpanded !== m.settled) bad = 'P4_SETTLED_MISMATCH';
    if (!bad && b.settledListEl.classList.contains('hidden') === m.settled) bad = 'P5_SETTLED_VISIBILITY';
    if (!bad && !m.hasTasks && !b.root.classList.contains('hidden')) bad = 'P6_EMPTY_BOARD_VISIBLE';
    b.dispose();
    return bad ? { ...m, trace, __bad: bad } : { ...m, trace };
  },
  keyOf: (s) => JSON.stringify([s.open, s.settled, s.hasTasks, s.agent]),
  check: (s) => s.__bad || '',
});
process.stdout.write(JSON.stringify(res));
"""
    )
    assert out["violation"] is None, out["violation"]
    assert out["truncated"] is False
    assert out["states"] >= 8
