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
}} from '{STATIC_URI}orchestration_state.js';
{_BFS_HELPER}

const TASKS = [
  {{ taskId: 't1', specialist: 'coder', senderSpecialist: 'main' }},
  {{ taskId: 't2', specialist: 'eval', senderSpecialist: 'coder' }},
];
const STATUSES = ['running', 'queued', 'need_decision', 'done', 'blocked'];
let init = createOrchestrationState();
for (const t of TASKS) {{
  init = stepOrchestration(init, {{ type: 'task_status', ...t, status: 'running' }});
}}
const EVENTS = [
  ...TASKS.flatMap((t) => STATUSES.map((st) => ({{
    type: 'task_status', ...t, status: st, label: t.taskId + ':' + st,
  }}))),
  ...['main', 'coder', 'eval'].map((a) => ({{ type: 'switch_tab', agent: a, label: 'tab(' + a + ')' }})),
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
        if (ev.status === 'blocked' || ev.status === 'need_decision') {{
          const hit = next.lastIntents.find((i) =>
            i.threadKey === 'web:hci' && i.taskId === ev.taskId &&
            (i.kind === ev.status) && i.level === 'urgent' &&
            i.title.includes('HCI 优化') && i.title.includes(ev.specialist) && Boolean(i.body));
          if (!hit) return {{ ...next, __bad: 'N5_3_MISSING_URGENT_ALERT' }};
        }}
      }}
      return next;
    }},
    keyOf: (s) => JSON.stringify([
      Object.entries(s.tasks).map(([k, v]) => [k, v.status]).sort(),
      s.activeAgent, s.background,
      Object.keys(s.notifications).sort().map((k) => [k, s.notifications[k].kind, (s.notifications[k].specs || []).join(',')]),
    ]),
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
      const c = summarizeBoardTasks(Object.values(s.tasks), 'main').counts;
      const total = c.done + c.running + c.queued + c.waiting + c.blocked;
      if (total !== Object.keys(s.tasks).length) return 'N5_5_PROGRESS_NOT_CONSERVED';
      return '';
    }},
  }});
}}
const clean = run({{}});
const mutSenderOnly = run({{ senderOnlyBoardFilter: true }});
const mutBareSymbol = run({{ symbolOnlyTabs: true }});
const mutSilentBlocked = run({{ silentBlocked: true }});
const mutDoneStorm = run({{ unaggregatedDone: true }});
process.stdout.write(JSON.stringify({{ clean, mutSenderOnly, mutBareSymbol, mutSilentBlocked, mutDoneStorm }}));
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
  {{ hash: '#web%3At1', search: '?thread=web%3At2', label: 'url(#t1+?t2)' }},
];
const EVENTS = [
  ...['live', 'connecting…', 'retry…', '连接失败'].map((st) => ({{ type: 'sse', status: st, label: 'sse(' + st + ')' }})),
  {{ type: 'tick_2s', label: 'tick_2s' }},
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
    step: (s, ev) => stepConnection(s, ev, opts),
    keyOf: (s) => JSON.stringify([s.status, s.durationBucket, s.openThread, s.lastThread, s.notice, s.mobilePage, s.running]),
    check: (s, ev) => {{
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
        if (q && !KNOWN.includes(q)) {{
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
process.stdout.write(JSON.stringify({{ clean, mutNoBanner, mutIgnoreQuery, mutSilentMissing }}));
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
