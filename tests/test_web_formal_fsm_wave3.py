"""Wave 3 formal BFS + regression tests for N1–N4 HCI safety & layering nodes.

N1: Cross-specialist pending decision queue + shortcut isolation.
N2: Single-task stop vs confirmed global stop (backend + frontend).
N3: Feed provenance layering (protocol envelope stripping + receipt cards).
N4: Send-mode affordance == submitted consequence (describeSendUi).

Every BFS drives the exact production ES modules under src/nika/web/static/.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from tests.support import STATIC_URI, run_web_module

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/nika/web/static"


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
# BFS driver shared by the four formal models (executed inside Node so the
# exact production ES modules are exercised with zero re-implementation).
# ---------------------------------------------------------------------------

_BFS_HELPER = """
export function bfsExplore({ init, events, step, keyOf, check, opts = {}, maxStates = 40000 }) {
  const startKey = keyOf(init);
  const initErr = check(init, null);
  if (initErr) {
    return { states: 1, transitions: 0, violation: { invariant: initErr, trace: [] } };
  }
  const seen = new Map([[startKey, init]]);
  const queue = [{ state: init, trace: [] }];
  let head = 0;
  let transitions = 0;
  while (head < queue.length && seen.size < maxStates) {
    const cur = queue[head++];
    for (const ev of events(cur.state)) {
      const next = step(cur.state, ev, opts);
      transitions++;
      const bad = check(next, ev);
      const trace = [...cur.trace, ev.label];
      if (bad) {
        return { states: seen.size, transitions, violation: { invariant: bad, trace } };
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


# ---------------------------------------------------------------------------
# N1 — Pending decision queue FSM: unit + integration + BFS
# ---------------------------------------------------------------------------


def test_n1_decision_queue_bfs_zero_violations() -> None:
    script = f"""
import {{
  createDecisionState,
  stepDecision,
  describeDecisionQueue,
}} from '{STATIC_URI}decision_state.js';
{_BFS_HELPER}

const SPECS = ['main', 'coder', 'eval'];
const APPROVALS = [
  {{ id: 'a1', taskId: 't1', specialist: 'coder', text: '允许读取配置？', brief: {{ scope: 'file_read' }}, seq: 1 }},
  {{ id: 'a2', taskId: 't2', specialist: 'eval', text: '允许执行 rm -rf build？', brief: {{ scope: 'dangerous_bash' }}, seq: 2 }},
];
function eventsFor(s) {{
  const evs = [
    ...APPROVALS.map((a) => ({{ type: 'raise', ...a, label: 'raise(' + a.id + ')' }})),
    ...SPECS.map((sp) => ({{ type: 'switch_tab', specialist: sp, label: 'switch_tab(' + sp + ')' }})),
    {{ type: 'focus', zone: 'composer', label: 'focus(composer)' }},
    {{ type: 'focus', zone: 'decision', label: 'focus(decision)' }},
    {{ type: 'shortcut', key: 'Enter', metaKey: true, label: 'cmd_enter' }},
    {{ type: 'cycle', delta: 1, label: 'cycle_next' }},
  ];
  if (s.items.length > 0) {{
    evs.push({{ type: 'decide', decision: 'approve', label: 'approve_active' }});
    evs.push({{ type: 'decide', decision: 'reject', label: 'reject_active' }});
  }}
  return evs;
}}
function checkAll(s, opts) {{
  const view = describeDecisionQueue(s, opts);
  if (view.visible !== (s.items.length > 0)) return 'D1_BAR_HIDDEN_WHILE_PENDING';
  if (new Set(s.items.map((i) => i.id)).size !== s.items.length) return 'D2_DUPLICATE_APPROVAL';
  if (s.items.length > 0 && !s.items.some((i) => i.id === s.activeId)) return 'D2_DANGLING_ACTIVE_ID';
  if (s.items.length === 0 && s.activeId !== '') return 'D2_STALE_ACTIVE_ID_ON_EMPTY';
  if (view.current && view.current.risk === 'high' && !view.focusNoteByDefault) return 'D5_HIGH_RISK_NOT_FOCUSING_NOTE';
  return '';
}}
function run(opts) {{
  return bfsExplore({{
    init: createDecisionState(),
    events: eventsFor,
    step: (s, ev) => {{
      const before = s;
      const next = stepDecision(s, ev, opts);
      // Stateful single-step invariants checked via transition wrapper
      if (ev.type === 'raise' && before.items.length > 0) {{
        for (const old of before.items) {{
          if (!next.items.some((i) => i.id === old.id)) {{
            return {{ ...next, __bad: 'D2_OVERWRITTEN_PENDING_APPROVAL' }};
          }}
        }}
      }}
      if (ev.type === 'shortcut') {{
        const zone = ev.zone || before.focusZone;
        if (zone !== 'decision' && (next.resolved.length !== before.resolved.length || next.items.length !== before.items.length)) {{
          return {{ ...next, __bad: 'D3_COMPOSER_SHORTCUT_APPROVED' }};
        }}
        if (zone === 'decision' && before.items.length > 0) {{
          const rec = next.resolved[next.resolved.length - 1];
          if (!rec || rec.id !== before.activeId) return {{ ...next, __bad: 'D4_SHORTCUT_TARGET_MISMATCH' }};
        }}
      }}
      if (ev.type === 'decide' && before.items.length > 0) {{
        const rec = next.resolved[next.resolved.length - 1];
        if (!rec || rec.id !== before.activeId) return {{ ...next, __bad: 'D4_DECIDE_TARGET_MISMATCH' }};
        if (next.items.length > 0 && !next.activeId) return {{ ...next, __bad: 'D4_DID_NOT_FOCUS_NEXT_PENDING' }};
      }}
      return next;
    }},
    keyOf: (s) => JSON.stringify([s.items.map((i) => i.id), s.activeId, s.activeTab, s.focusZone]),
    check: (s) => s.__bad || checkAll(s, opts),
    opts,
  }});
}}
const clean = run({{}});
// Mutant 1: legacy singleton #decisionBar (later approval overwrites earlier one).
const mutSingleton = run({{ singleton: true }});
// Mutant 2: legacy global Cmd+Enter intercepts from composer and approves.
const mutGlobalKey = run({{ globalShortcut: true }});
// Mutant 3: legacy tab-scoped bar hides coder's approval when main tab is focused.
const mutTabScoped = run({{ tabScoped: true }});
process.stdout.write(JSON.stringify({{ clean, mutSingleton, mutGlobalKey, mutTabScoped }}));
"""
    out = _node_json(script)
    assert out["clean"]["violation"] is None, out["clean"]["violation"]
    assert out["clean"]["truncated"] is False
    assert out["clean"]["states"] >= 30
    assert out["mutSingleton"]["violation"]["invariant"] == "D2_OVERWRITTEN_PENDING_APPROVAL"
    assert out["mutSingleton"]["violation"]["trace"] == ["raise(a1)", "raise(a2)"]
    assert out["mutGlobalKey"]["violation"]["invariant"] == "D3_COMPOSER_SHORTCUT_APPROVED"
    assert len(out["mutGlobalKey"]["violation"]["trace"]) <= 3
    assert out["mutTabScoped"]["violation"]["invariant"] == "D1_BAR_HIDDEN_WHILE_PENDING"


def test_n1_decision_queue_ui_copy_and_auto_advance() -> None:
    out = _node_json(
        f"import {{ createDecisionState, stepDecision, describeDecisionQueue }} from '{STATIC_URI}decision_state.js';\n"
        "let s = createDecisionState();\n"
        "s = stepDecision(s, { type: 'raise', id: 'a1', taskId: 't1', specialist: 'coder', text: 'coder 请求写文件', seq: 1 });\n"
        "s = stepDecision(s, { type: 'raise', id: 'a2', taskId: 't2', specialist: 'eval', text: 'eval 请求高危命令', brief: { scope: 'dangerous_bash' }, seq: 2 });\n"
        "s = stepDecision(s, { type: 'switch_tab', specialist: 'main' });\n"
        "const v1 = describeDecisionQueue(s);\n"
        "s = stepDecision(s, { type: 'cycle', delta: 1 });\n"
        "const v2 = describeDecisionQueue(s);\n"
        "s = stepDecision(s, { type: 'decide', decision: 'approve' });\n"
        "const v3 = describeDecisionQueue(s);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  pos1: v1.positionText, badge1: v1.badgeText, vis1: v1.visible,\n"
        "  pos2: v2.positionText, badge2: v2.badgeText, note2: v2.focusNoteByDefault,\n"
        "  pos3: v3.positionText, badge3: v3.badgeText, resolved: s.resolved,\n"
        "}));"
    )
    assert out["pos1"] == "待拍板 1/2"
    assert out["badge1"] == "[coder]"
    assert out["vis1"] is True
    assert out["pos2"] == "待拍板 2/2"
    assert out["badge2"] == "[eval]"
    assert out["note2"] is True
    assert out["pos3"] == "待拍板 1/1"
    assert out["badge3"] == "[coder]"
    assert out["resolved"] == [{"id": "a2", "taskId": "t2", "decision": "approve"}]


def test_n1_controls_shortcut_isolated_from_msg_input_and_textareas() -> None:
    out = run_web_module(
        f"import {{ bindGlobalUi, showApprovalUi }} from '{STATIC_URI}controls.js';\n"
        "const bar = fakeDoc.getElementById('decisionBar');\n"
        "bar.classList.add('hidden');\n"
        "const note = fakeDoc.getElementById('decisionNote');\n"
        "note.tagName = 'TEXTAREA';\n"
        "bar.append(note);\n"
        "const input = fakeDoc.getElementById('msgInput');\n"
        "input.tagName = 'TEXTAREA';\n"
        "const decisions = [];\n"
        "fakeDoc.listeners = {};\n"
        "fakeDoc.addEventListener = (t, fn) => (fakeDoc.listeners[t] ||= []).push(fn);\n"
        "bindGlobalUi(fakeDoc, { addEventListener() {} }, { onDecide: (d) => decisions.push(d) });\n"
        "showApprovalUi(fakeDoc, { id: 'a1', taskId: 't1', specialist: 'coder', text: '高危操作', brief: { scope: 'dangerous_bash' } });\n"
        "const highRiskFocusedNote = fakeDoc.activeElement === note;\n"
        "const fire = (target, key = 'Enter', metaKey = true) => {\n"
        "  let prevented = false;\n"
        "  fakeDoc.activeElement = target;\n"
        "  for (const fn of fakeDoc.listeners.keydown) fn({ target, key, metaKey, ctrlKey: false, preventDefault: () => { prevented = true; } });\n"
        "  return prevented;\n"
        "};\n"
        "const preventedInMsg = fire(input);\n"
        "const decisionsAfterMsg = decisions.length;\n"
        "const preventedInQueueEdit = fire(fakeDoc.getElementById('queueEditInput'));\n"
        "const preventedInNote = fire(note);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  highRiskFocusedNote, preventedInMsg, decisionsAfterMsg, preventedInQueueEdit, preventedInNote, decisions,\n"
        "}));"
    )
    assert out["highRiskFocusedNote"] is True
    assert out["preventedInMsg"] is False
    assert out["decisionsAfterMsg"] == 0
    assert out["preventedInQueueEdit"] is False
    assert out["preventedInNote"] is True
    assert out["decisions"] == ["approve"]


def test_n1_feed_queue_survives_tab_switch_and_multiple_approvals() -> None:
    out = run_web_module(
        f"import {{ FeedView }} from '{STATIC_URI}turns.js';\n"
        f"import {{ showApprovalUi }} from '{STATIC_URI}controls.js';\n"
        "fakeDoc.getElementById('decisionBar').classList.add('hidden');\n"
        "let shown = [];\n"
        "let currentAgent = 'coder';\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  activeAgent: () => currentAgent,\n"
        "  onApproval: (a) => { shown.push(a?.id || null); showApprovalUi(fakeDoc, a); },\n"
        "});\n"
        "feed.applyEvent({ kind: 'need_decision', task_id: 't_coder', specialist: 'coder', seq: 1, payload: { approval_id: 'ap_c', text: 'coder 待拍板' } });\n"
        "feed.applyEvent({ kind: 'need_decision', task_id: 't_eval', specialist: 'eval', seq: 2, payload: { approval_id: 'ap_e', text: 'eval 待拍板' } });\n"
        "const idsBefore = feed.pendingApprovalIds();\n"
        "currentAgent = 'main';\n"
        "feed.applyFilter();\n"
        "const barHiddenOnMain = fakeDoc.getElementById('decisionBar').classList.contains('hidden');\n"
        "const posOnMain = fakeDoc.getElementById('decisionPos').textContent;\n"
        "const activeIdOnMain = feed.approvalId;\n"
        "const targetTask = feed.taskIdForApproval(activeIdOnMain);\n"
        "feed.clearApproval(targetTask);\n"
        "const nextTask = feed.taskIdForApproval(feed.approvalId);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  idsBefore, barHiddenOnMain, posOnMain, activeIdOnMain, targetTask, nextTask, shownCount: shown.length,\n"
        "}));"
    )
    assert out["idsBefore"] == ["t_coder", "t_eval"]
    assert out["barHiddenOnMain"] is False
    assert out["posOnMain"] == "待拍板 1/2"
    assert out["targetTask"] == "t_coder"
    assert out["nextTask"] == "t_eval"
    assert out["shownCount"] >= 3


# ---------------------------------------------------------------------------
# N2 — Single-task stop vs global stop FSM + backend /control stop_task
# ---------------------------------------------------------------------------


def test_n2_task_stop_bfs_zero_violations_and_mutants() -> None:
    script = f"""
import {{
  createTaskStopState,
  stepTaskStop,
  describeGlobalStop,
  canStopTask,
}} from '{STATIC_URI}task_stop_state.js';
{_BFS_HELPER}

let s0 = createTaskStopState();
for (const t of [
  {{ taskId: 't_main', specialist: 'main', parentTaskId: '' }},
  {{ taskId: 't_coder', specialist: 'coder', parentTaskId: 't_main' }},
  {{ taskId: 't_eval', specialist: 'eval', parentTaskId: '' }},
]) {{
  s0 = stepTaskStop(s0, {{ type: 'sync', ...t, status: 'running' }});
}}
function eventsFor(s) {{
  const evs = [
    {{ type: 'click_global_stop', label: 'click_global_stop' }},
    {{ type: 'cancel_confirm', label: 'cancel_confirm' }},
    ...Object.keys(s.tasks).map((id) => ({{ type: 'stop_task', taskId: id, label: 'stop_task(' + id + ')' }})),
    ...Object.keys(s.tasks).map((id) => ({{ type: 'sync', taskId: id, status: 'stopped', label: 'ack_stopped(' + id + ')' }})),
  ];
  return evs;
}}
function run(opts) {{
  return bfsExplore({{
    init: s0,
    events: eventsFor,
    step: (before, ev) => {{
      const next = stepTaskStop(before, ev, opts);
      // S1: Single-task stop only touches that task and its subtree.
      if (ev.type === 'stop_task' && before.tasks[ev.taskId]?.status === 'running') {{
        const descendants = new Set([ev.taskId]);
        let grew = true;
        while (grew) {{
          grew = false;
          for (const t of Object.values(before.tasks)) {{
            if (descendants.has(t.parentTaskId) && !descendants.has(t.taskId)) {{
              descendants.add(t.taskId); grew = true;
            }}
          }}
        }}
        for (const [id, t] of Object.entries(before.tasks)) {{
          if (!descendants.has(id) && next.tasks[id]?.status !== t.status) {{
            return {{ ...next, __bad: 'S1_SINGLE_STOP_HIT_UNRELATED_TASK' }};
          }}
        }}
        if (next.lastIntent?.action !== 'stop_task' || next.lastIntent?.target !== ev.taskId) {{
          return {{ ...next, __bad: 'S3_SINGLE_STOP_WRONG_INTENT' }};
        }}
      }}
      // S2: Global stop with >1 running tasks requires confirmation first and never stops on first click.
      if (ev.type === 'click_global_stop') {{
        const desc = describeGlobalStop(before);
        if (desc.count > 1 && !before.confirmOpen) {{
          if (!next.confirmOpen) return {{ ...next, __bad: 'S2_MULTI_STOP_SKIPPED_CONFIRM' }};
          for (const [id, t] of Object.entries(before.tasks)) {{
            if (next.tasks[id]?.status !== t.status) return {{ ...next, __bad: 'S2_MULTI_STOP_ACTED_BEFORE_CONFIRM' }};
          }}
        }}
      }}
      return next;
    }},
    keyOf: (s) => JSON.stringify([s.tasks, s.confirmOpen]),
    check: (s) => {{
      if (s.__bad) return s.__bad;
      const d = describeGlobalStop(s);
      if (d.count > 1 && d.label !== '停止全部 (' + d.count + ')') return 'S2_GLOBAL_LABEL_MISSING_COUNT';
      if (d.count > 1 && !d.confirmText.includes('文件改动不丢失')) return 'S2_CONFIRM_MISSING_SAFETY_NOTE';
      for (const t of Object.values(s.tasks)) {{
        if ((t.status === 'done' || t.status === 'stopped') && canStopTask(t.status)) return 'S4_TERMINAL_TASK_STOPPABLE';
      }}
      return '';
    }},
    opts,
  }});
}}
const clean = run({{}});
// Mutant 4: legacy stop_task routed to global _stop_unlocked, killing every specialist on the card.
const mutGlobal = run({{ stopTaskIsGlobal: true }});
process.stdout.write(JSON.stringify({{ clean, mutGlobal }}));
"""
    out = _node_json(script)
    assert out["clean"]["violation"] is None, out["clean"]["violation"]
    assert out["clean"]["truncated"] is False
    assert out["clean"]["states"] >= 20
    assert out["mutGlobal"]["violation"]["invariant"] == "S1_SINGLE_STOP_HIT_UNRELATED_TASK"
    assert out["mutGlobal"]["violation"]["trace"] == ["stop_task(t_main)"] or out["mutGlobal"]["violation"]["trace"] == ["stop_task(t_eval)"]


def test_n2_dispatch_card_and_board_expose_single_task_stop_button() -> None:
    out = run_web_module(
        f"import {{ DispatchCard }} from '{STATIC_URI}dispatch_card.js';\n"
        f"import {{ DispatchBoard }} from '{STATIC_URI}dispatch_board.js';\n"
        "const stopped = [];\n"
        "const card = new DispatchCard(fakeDoc, { onStopTask: (id) => stopped.push(id) });\n"
        "card.update({ taskId: 'dt-1', specialist: 'coder', status: 'running' });\n"
        "const btn = card.root.querySelector('.dispatch-stop-btn');\n"
        "const btnHiddenRunning = !btn || btn.classList.contains('hidden');\n"
        "const btnText = btn ? btn.textContent : '';\n"
        "const btnTask = btn ? btn.dataset.stopTask : '';\n"
        "if (btn) btn.onclick({ stopPropagation() {} });\n"
        "card.update({ status: 'done', reportStatus: 'done', summary: 'ok' });\n"
        "const btnHiddenAfterDone = !btn || btn.classList.contains('hidden');\n"
        "const boardStopped = [];\n"
        "const board = new DispatchBoard(fakeDoc, { onStopTask: (id) => boardStopped.push(id) });\n"
        "board.applyTasks([{ task_id: 'bt-1', specialist: 'eval', status: 'queued', title: '排队任务' }]);\n"
        "const rowBtn = board.listEl.querySelector('.dispatch-board-stop');\n"
        "const rowBtnHidden = !rowBtn || rowBtn.classList.contains('hidden');\n"
        "if (rowBtn) rowBtn.onclick({ stopPropagation() {} });\n"
        "board.dispose();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  hasBtn: Boolean(btn) && !btnHiddenRunning, btnText, btnTask, stopped, btnHiddenAfterDone,\n"
        "  hasRowBtn: Boolean(rowBtn) && !rowBtnHidden, boardStopped,\n"
        "}));"
    )
    assert out["hasBtn"] is True
    assert "停止" in out["btnText"]
    assert out["btnTask"] == "dt-1"
    assert out["stopped"] == ["dt-1"]
    assert out["btnHiddenAfterDone"] is True
    assert out["hasRowBtn"] is True
    assert out["boardStopped"] == ["bt-1"]


# ---------------------------------------------------------------------------
# N3 — Feed provenance layering + dispatch card progressive disclosure
# ---------------------------------------------------------------------------


def test_n3_feed_provenance_envelopes_bfs_and_lanes() -> None:
    script = f"""
import {{ classifyFeedProvenance, stripProtocolEnvelope, FEED_LANE }} from '{STATIC_URI}feed_provenance.js';
{_BFS_HELPER}

const RUNTIME = '[RuntimeContext: role=main | source=web]\\n';
const MSG_CTX = '[MessageContext]\\nfrom: main（异步回包 · Web 会话「HCI」）\\nreply_to: 这是分身完成排队任务后的异步回包（不是牢大新发的消息）。\\nqueue: 当前无排队，处理完这一条即可回复。\\n\\n';
const REMINDER = '[QueueReminder]\\n你的消息按先来后到排队处理：\\n1. 看清谁在说话\\n2. 别串单\\n\\n';
const REPLY = '[异步回包 | peer_reply_t_child_1]\\n你之前通过 message_peer 发给 coder 的异步排队任务（task_id=t_child_1，含 wait=False 或忙时自动降级）已完成：\\n[coder report: done]\\n修好了 N1–N4，测试全绿。\\n[execution_receipt: steps=5 | tools=read×2,bash×2 | wiki_rev=none]\\n请验收后直接向牢大交付/汇总，或推进下一棒。';
const STEER = '[来自 牢大（本人插话，优先响应）]\\n先只做 N1，别动其他文件';
const HUMAN = '帮我把这 4 个 P0 问题修一下，先跑测试。';

const BODIES = [
  {{ kind: 'human', text: '帮我把这 4 个 P0 问题修一下，先跑测试。' }},
  {{ kind: 'steer', text: '[来自 牢大（本人插话，优先响应）]\\n先只做 N1，别动其他文件' }},
  {{ kind: 'reply', text: REPLY }},
];
const init = {{ runtime: false, msgCtx: false, reminder: false, body: 'human', sender: 'user', isSteer: false }};
const EVENTS = [
  {{ type: 'toggle', key: 'runtime', label: 'toggle_runtime' }},
  {{ type: 'toggle', key: 'msgCtx', label: 'toggle_msg_ctx' }},
  {{ type: 'toggle', key: 'reminder', label: 'toggle_reminder' }},
  ...['human', 'steer', 'reply'].map((b) => ({{ type: 'body', value: b, label: 'body(' + b + ')' }})),
  ...['user', 'peer_reply', 'agent', ''].map((s) => ({{ type: 'sender', value: s, label: 'sender(' + (s || 'none') + ')' }})),
];
function step(s, ev) {{
  const n = {{ ...s }};
  if (ev.type === 'toggle') n[ev.key] = !n[ev.key];
  if (ev.type === 'body') n.body = ev.value;
  if (ev.type === 'sender') n.sender = ev.value;
  const body = BODIES.find((b) => b.kind === n.body);
  n.isSteer = n.body === 'steer' && n.sender === 'user';
  const text = (n.runtime ? RUNTIME : '') + (n.msgCtx ? MSG_CTX : '') + (n.reminder ? REMINDER : '') + body.text;
  n.prov = classifyFeedProvenance({{ text, role: 'user', sender: n.sender, senderSpecialist: n.sender === 'peer_reply' ? 'coder' : '', isSteer: n.isSteer }});
  n.mustKeep = n.body === 'steer' ? '先只做 N1，别动其他文件' : body.kind === 'reply' ? '修好了 N1–N4，测试全绿。' : body.text;
  return n;
}}
function check(s) {{
  if (!s.prov) return '';
  const p = s.prov;
  // P1: Protocol envelopes never leak into visible text.
  for (const token of ['[RuntimeContext', '[MessageContext]', '[QueueReminder]', '[execution_receipt:', '[异步回包 | peer_reply_', '[来自 牢大']) {{
    if (p.cleanText.includes(token)) return 'P1_PROTOCOL_LEAK:' + token;
  }}
  const isReceipt = s.sender === 'peer_reply' || s.body === 'reply';
  const isAgent = s.sender === 'agent';
  // P2: Human words are preserved verbatim, and human speech always stays a user bubble.
  if (!p.cleanText.includes(s.mustKeep)) return 'P2_LOST_CONTENT:' + s.body;
  if (!isReceipt && !isAgent) {{
    if (!p.isUserBubble || p.isReceiptCard) return 'P2_HUMAN_NOT_USER_BUBBLE';
    if (s.body === 'steer' && p.lane !== FEED_LANE.STEER) return 'P2_STEER_LANE_MISMATCH';
    if (s.body === 'human' && !s.isSteer && p.lane !== FEED_LANE.USER) return 'P2_USER_LANE_MISMATCH';
  }}
  // P3: Agent async replies ALWAYS render as compact receipt cards, never as user bubbles.
  if (isReceipt) {{
    if (p.lane !== FEED_LANE.RECEIPT || p.isUserBubble || !p.isReceiptCard) return 'P3_REPLY_MASQUERADES_AS_USER';
    if (p.senderSpecialist !== 'coder') return 'P3_REPLY_MISSING_SPECIALIST';
  }}
  if (isAgent && !isReceipt && p.lane !== FEED_LANE.PEER) return 'P3_AGENT_NOT_PEER_LANE';
  return '';
}}
const res = bfsExplore({{
  init: step(init, {{ type: 'noop' }}),
  events: () => EVENTS,
  step,
  keyOf: (s) => JSON.stringify([s.runtime, s.msgCtx, s.reminder, s.body, s.sender]),
  check,
}});
process.stdout.write(JSON.stringify({{ failures: res.violation ? [res.violation] : [], states: res.states, transitions: res.transitions, truncated: res.truncated }}));
"""
    out = _node_json(script)
    assert out["failures"] == [], out["failures"]
    assert out["truncated"] is False
    assert out["states"] >= 90


def test_n3_turns_render_peer_reply_as_receipt_card_not_user_bubble() -> None:
    out = run_web_module(
        f"import {{ FeedView }} from '{STATIC_URI}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyEvent({\n"
        "  kind: 'task_started', task_id: 'pr_1', specialist: 'main', seq: 1,\n"
        "  payload: { sender: 'peer_reply', sender_specialist: 'coder', prompt: '[异步回包 | peer_reply_c1]\\n你之前通过 message_peer 发给 coder 的异步排队任务已完成：\\n[coder report: done]\\n回执摘要：已修复 bug\\n[execution_receipt: steps=3 | tools=bash×3 | wiki_rev=none]' },\n"
        "});\n"
        "const view = feed.turns.get('pr_1');\n"
        "const receipt = view.root.querySelector('.peer-receipt-card');\n"
        "const userBubble = view.root.querySelector('.user-line');\n"
        "feed.applyEvent({\n"
        "  kind: 'task_started', task_id: 'u_1', specialist: 'main', seq: 2,\n"
        "  payload: { prompt: '[RuntimeContext: role=main | source=web]\\n[MessageContext]\\nfrom: 牢大（本人直聊 · Web 会话）\\nreply_to: 直接回复\\nqueue: 当前无排队\\n\\n牢大本人的问题' },\n"
        "});\n"
        "const uView = feed.turns.get('u_1');\n"
        "const uBubble = uView.root.querySelector('.user-line');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  hasReceipt: Boolean(receipt), hasUserBubbleOnReply: Boolean(userBubble),\n"
        "  receiptText: receipt ? receipt.textContent : '',\n"
        "  hasUserBubbleOnHuman: Boolean(uBubble),\n"
        "  humanText: uBubble ? uBubble.textContent : '',\n"
        "}));"
    )
    assert out["hasReceipt"] is True
    assert out["hasUserBubbleOnReply"] is False
    assert "coder" in out["receiptText"]
    assert "[execution_receipt:" not in out["receiptText"]
    assert out["hasUserBubbleOnHuman"] is True
    assert "牢大本人的问题" in out["humanText"]
    assert "[MessageContext]" not in out["humanText"]


def test_n3_dispatch_card_done_collapses_goal_and_expands_summary() -> None:
    out = run_web_module(
        f"import {{ DispatchCard }} from '{STATIC_URI}dispatch_card.js';\n"
        "const card = new DispatchCard(fakeDoc, {});\n"
        "card.update({\n"
        "  taskId: 'dc-1', specialist: 'coder', status: 'running',\n"
        "  dispatch: { goal: '实现 FSM', files: [], constraints: '不要改 main', acceptance: '测试全绿', truncated: false },\n"
        "});\n"
        "const goalVisibleRunning = !card.body.classList.contains('hidden');\n"
        "card.update({ status: 'done', reportStatus: 'done', summary: '回执摘要：完成实现与 BFS 证明' });\n"
        "const cardOpenDone = card.open;\n"
        "const summaryVisibleDone = !card.foot.classList.contains('hidden');\n"
        "const goalCollapsedDone = card.body.classList.contains('hidden');\n"
        "process.stdout.write(JSON.stringify({ goalVisibleRunning, cardOpenDone, summaryVisibleDone, goalCollapsedDone }));"
    )
    assert out["goalVisibleRunning"] is True
    assert out["cardOpenDone"] is True
    assert out["summaryVisibleDone"] is True
    assert out["goalCollapsedDone"] is True


# ---------------------------------------------------------------------------
# N4 — Send-mode affordance == submitted payload (BFS)
# ---------------------------------------------------------------------------


def test_n4_send_ui_bfs_affordance_equals_consequence_and_mutant() -> None:
    script = f"""
import {{ describeSendUi, captureSubmitSnapshot }} from '{STATIC_URI}composer_state.js';
{_BFS_HELPER}

const init = {{ sendMode: 'steer', isRunning: false, targetSpecialist: 'coder', targetStatus: 'idle' }};
const EVENTS = [
  {{ type: 'toggle_mode', label: 'toggle_mode' }},
  {{ type: 'set_running', value: true, label: 'run_start' }},
  {{ type: 'set_running', value: false, label: 'run_end' }},
  {{ type: 'set_spec', value: 'coder', label: 'spec(coder)' }},
  {{ type: 'set_spec', value: 'eval', label: 'spec(eval)' }},
  {{ type: 'set_status', value: 'need_decision', label: 'awaiting_decision' }},
  {{ type: 'set_status', value: 'running', label: 'status_running' }},
  {{ type: 'submit', label: 'submit' }},
];
function step(s, ev, opts) {{
  let n = {{ ...s, lastUi: null, lastSubmittedMode: '' }};
  if (ev.type === 'toggle_mode') n.sendMode = n.sendMode === 'queue' ? 'steer' : 'queue';
  if (ev.type === 'set_running') n.isRunning = ev.value;
  if (ev.type === 'set_spec') n.targetSpecialist = ev.value;
  if (ev.type === 'set_status') n.targetStatus = ev.value;
  if (ev.type === 'submit') {{
    const ui = describeSendUi(s);
    const snap = captureSubmitSnapshot({{ text: 'hi', attachments: [], sendMode: ui.sendMode }});
    n.lastSubmittedMode = ({{ send_mode: snap.sendMode }}).send_mode;
    n.lastUi = opts.hardcodedSteerTooltip && s.isRunning
      ? {{ ...ui, sendTitle: '插话 (Enter)', sendAriaLabel: '向运行中的任务插话' }}
      : ui;
  }}
  return n;
}}
function check(s) {{
  const live = describeSendUi(s);
  if (s.isRunning && s.sendMode === 'queue' && live.sendTitle.includes('插话')) return 'C1_LIVE_QUEUE_TOOLTIP_SAYS_STEER';
  const ui = s.lastUi || live;
  const submitted = s.lastSubmittedMode || ui.sendMode;
  // C1: Mode toggle label, send button tooltip, and submitted send_mode must agree.
  if (submitted === 'queue') {{
    if (!ui.modeLabel.includes('排队')) return 'C1_QUEUE_MODE_LABEL_LIES';
    if (s.isRunning && (ui.sendTitle.includes('插话') || ui.sendAriaLabel.includes('插话'))) return 'C1_QUEUE_TOOLTIP_SAYS_STEER';
    if (s.isRunning && !ui.sendTitle.includes('队列')) return 'C1_QUEUE_TOOLTIP_MISSING_QUEUE';
  }} else {{
    if (!ui.modeLabel.includes('立即插话')) return 'C1_STEER_MODE_LABEL_LIES';
    if (s.isRunning && (ui.sendTitle.includes('队列') || ui.sendAriaLabel.includes('队列'))) return 'C1_STEER_TOOLTIP_SAYS_QUEUE';
    if (s.isRunning && !ui.sendTitle.includes('插话')) return 'C1_STEER_TOOLTIP_MISSING_STEER';
  }}
  return '';
}}
const clean = bfsExplore({{
  init, events: () => EVENTS, step: (s, ev) => step(s, ev, {{}}),
  keyOf: (s) => JSON.stringify([s.sendMode, s.isRunning, s.targetSpecialist, s.targetStatus, s.lastSubmittedMode || '', s.lastUi?.sendTitle || '']),
  check,
}});
const mutant = bfsExplore({{
  init, events: () => EVENTS, step: (s, ev) => step(s, ev, {{ hardcodedSteerTooltip: true }}),
  keyOf: (s) => JSON.stringify([s.sendMode, s.isRunning, s.targetSpecialist, s.targetStatus, s.lastSubmittedMode || '', s.lastUi?.sendTitle || '']),
  check,
}});
process.stdout.write(JSON.stringify({{ clean, mutant }}));
"""
    out = _node_json(script)
    assert out["clean"]["violation"] is None, out["clean"]["violation"]
    assert out["clean"]["truncated"] is False
    assert out["clean"]["states"] >= 20
    assert out["mutant"]["violation"]["invariant"] == "C1_QUEUE_TOOLTIP_SAYS_STEER"


def test_n4_controls_and_composer_use_describe_send_ui() -> None:
    out = run_web_module(
        f"import {{ setRunningUi }} from '{STATIC_URI}controls.js';\n"
        f"import {{ ComposerController }} from '{STATIC_URI}composer.js';\n"
        "const toggle = fakeDoc.getElementById('sendModeToggle');\n"
        "const send = fakeDoc.getElementById('sendBtn');\n"
        "fakeDoc.getElementById('specSel').value = 'coder';\n"
        "const composer = makeComposer(ComposerController);\n"
        "composer.sendMode = 'queue';\n"
        "composer.syncSendModeUi();\n"
        "setRunningUi(fakeDoc, true, 'coder · running', { targetSpecialist: 'coder' });\n"
        "const queueState = {\n"
        "  modeLabel: toggle.textContent,\n"
        "  sendTitle: send.title,\n"
        "  sendAria: send.getAttribute('aria-label'),\n"
        "};\n"
        "composer.sendMode = 'steer';\n"
        "composer.syncSendModeUi();\n"
        "setRunningUi(fakeDoc, true, 'coder · running', { targetSpecialist: 'coder' });\n"
        "const steerState = {\n"
        "  modeLabel: toggle.textContent,\n"
        "  sendTitle: send.title,\n"
        "  sendAria: send.getAttribute('aria-label'),\n"
        "};\n"
        "process.stdout.write(JSON.stringify({ queueState, steerState }));"
    )
    assert out["queueState"]["modeLabel"] == "模式：排队 ▾"
    assert "队列" in out["queueState"]["sendTitle"]
    assert "插话" not in out["queueState"]["sendTitle"]
    assert "插话" not in out["queueState"]["sendAria"]
    assert out["steerState"]["modeLabel"] == "模式：立即插话 ▾"
    assert "插话" in out["steerState"]["sendTitle"]
    assert "队列" not in out["steerState"]["sendTitle"]


async def test_n2_backend_stop_task_cancels_only_target_subtree(
    tmp_path: Path,
) -> None:
    from contextlib import asynccontextmanager

    import httpx

    from nika.contracts import (
        IngressEnvelope,
        ReplyKind,
        ReplyTarget,
        TaskKind,
        TaskStatus,
    )
    from nika.im.feishu import FeishuAdapter
    from nika.storage.ledger_records import ChildTaskSpec
    from nika.web.auth import SingleUserAuth
    from nika.web.http_app import HttpDaemonDeps, create_http_app
    from tests.support import scheduler_stack

    @asynccontextmanager
    async def _client(deps: HttpDaemonDeps):
        app = create_http_app(deps)
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        )
        login = await client.post("/auth/login", json={"password": "pw"})
        client.cookies.set("nika_session", login.cookies["nika_session"])
        try:
            yield client
        finally:
            await client.aclose()

    async with scheduler_stack(tmp_path) as st:
        tk = "web:stop_scope"
        other_tk = "web:other_card"
        main_env = await st.ledger.accept_ingress(
            IngressEnvelope(
                "m1", "web", tk, "main work", ReplyTarget(ReplyKind.WEB_ONLY)
            )
        )
        assert main_env.task is not None
        main_id = main_env.task.task_id
        await st.ledger.mark_task_running(main_id)
        eval_task = await st.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_eval",
                origin_call_id="call_eval",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="eval",
                depth=0,
                prompt="independent eval task",
            )
        )
        await st.ledger.mark_task_running(eval_task.task_id)
        eval_child = await st.ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=eval_task.task_id,
                origin_event_id="ev_eval_child",
                origin_call_id="call_eval_child",
                thread_key=tk,
                kind=TaskKind.CONSULT,
                specialist="eval",
                depth=1,
                prompt="eval child",
            )
        )
        foreign_task = await st.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_foreign",
                origin_call_id="call_foreign",
                thread_key=other_tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="foreign card task",
            )
        )
        await st.ledger.mark_task_running(foreign_task.task_id)

        deps = HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=st.sched, allowlist=frozenset()
            ),
            auth=SingleUserAuth.from_plaintext("pw"),
            ledger=st.ledger,
            scheduler=st.sched,
            event_bus=st.sched._deps.event_bus,
        )
        async with _client(deps) as client:
            missing = await client.post(
                f"/api/threads/{tk}/control", json={"action": "stop_task"}
            )
            assert missing.status_code == 400

            foreign = await client.post(
                f"/api/threads/{tk}/control",
                json={"action": "stop_task", "task_id": foreign_task.task_id},
            )
            assert foreign.status_code == 200
            assert foreign.json()["ok"] is False
            foreign_after = await st.ledger.get_task(foreign_task.task_id)
            assert foreign_after is not None
            assert foreign_after.status == TaskStatus.RUNNING

            res = await client.post(
                f"/api/threads/{tk}/control",
                json={"action": "stop_task", "task_id": eval_task.task_id},
            )
            assert res.status_code == 200
            body = res.json()
            assert body["ok"] is True
            assert body["task_id"] == eval_task.task_id

        eval_after = await st.ledger.get_task(eval_task.task_id)
        child_after = await st.ledger.get_task(eval_child.task_id)
        main_after = await st.ledger.get_task(main_id)
        assert eval_after is not None and eval_after.status == TaskStatus.FAILED
        assert child_after is not None and child_after.status == TaskStatus.FAILED
        assert main_after is not None and main_after.status == TaskStatus.RUNNING
        assert main_after.stop_reason == ""
