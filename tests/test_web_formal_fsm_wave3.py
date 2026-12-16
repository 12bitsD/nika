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
  {{ id: 'a1b', taskId: 't1', specialist: 'coder', text: '允许写入配置？', brief: {{ scope: 'file_write' }}, seq: 3 }},
];
function eventsFor(s) {{
  const evs = [
    ...APPROVALS.map((a) => ({{ type: 'raise', ...a, label: 'raise(' + a.id + ')' }})),
    {{ type: 'raise', ...APPROVALS[0], label: 'replay(a1)' }},
    ...SPECS.map((sp) => ({{ type: 'switch_tab', specialist: sp, label: 'switch_tab(' + sp + ')' }})),
    {{ type: 'focus', zone: 'composer', label: 'focus(composer)' }},
    {{ type: 'focus', zone: 'decision', label: 'focus(decision)' }},
    {{ type: 'focus', zone: 'note', label: 'focus(note)' }},
    {{ type: 'shortcut', key: 'Enter', metaKey: true, label: 'cmd_enter' }},
    {{ type: 'shortcut', key: 'Enter', metaKey: true, repeat: true, zone: 'decision', label: 'cmd_enter_repeat' }},
    {{ type: 'shortcut', key: 'Enter', metaKey: true, zone: 'note', allowApprove: false, label: 'cmd_enter_note' }},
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
  if (s.resolved.length > 128 || s.resolvedOrder.length > 128) return 'D9_UNBOUNDED_RESOLVED';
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
      if (ev.type === 'raise') {{
        if (before.items.length > 0) {{
          for (const old of before.items) {{
            if (!next.items.some((i) => i.id === old.id)) {{
              return {{ ...next, __bad: 'D2_OVERWRITTEN_PENDING_APPROVAL' }};
            }}
          }}
        }}
        if ((before.resolvedSeq?.[ev.id] || 0) >= ev.seq && next.items.some((i) => i.id === ev.id)) {{
          return {{ ...next, __bad: 'D6_REPLAY_RESURRECTED_APPROVAL' }};
        }}
      }}
      if (ev.type === 'shortcut') {{
        if (ev.repeat && next.resolved.length !== before.resolved.length) {{
          return {{ ...next, __bad: 'D7_KEY_REPEAT_APPROVED' }};
        }}
        if (ev.allowApprove === false && next.resolved.length !== before.resolved.length) {{
          return {{ ...next, __bad: 'D8_NOTE_CMD_ENTER_APPROVED' }};
        }}
        const zone = ev.zone || before.focusZone;
        if (zone !== 'decision' && (next.resolved.length !== before.resolved.length || next.items.length !== before.items.length)) {{
          return {{ ...next, __bad: 'D3_COMPOSER_SHORTCUT_APPROVED' }};
        }}
        if (zone === 'decision' && !ev.repeat && before.items.length > 0) {{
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
    keyOf: (s) => JSON.stringify([s.items.map((i) => i.id), s.activeId, s.activeTab, s.focusZone, s.resolvedOrder]),
    check: (s) => s.__bad || checkAll(s, opts),
    opts,
  }});
}}
const clean = run({{}});
const mutSingleton = run({{ singleton: true }});
const mutGlobalKey = run({{ globalShortcut: true }});
const mutTabScoped = run({{ tabScoped: true }});
const mutDedupByTask = run({{ dedupByTask: true }});
const mutReplay = run({{ ignoreReplay: true }});
const mutRepeat = run({{ allowRepeat: true }});
const mutNoteApprove = run({{ allowNoteApprove: true }});
process.stdout.write(JSON.stringify({{ clean, mutSingleton, mutGlobalKey, mutTabScoped, mutDedupByTask, mutReplay, mutRepeat, mutNoteApprove }}));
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
    assert out["mutDedupByTask"]["violation"]["invariant"] == "D2_OVERWRITTEN_PENDING_APPROVAL"
    assert out["mutDedupByTask"]["violation"]["trace"] == ["raise(a1)", "raise(a1b)"]
    assert out["mutReplay"]["violation"]["invariant"] == "D6_REPLAY_RESURRECTED_APPROVAL"
    assert out["mutRepeat"]["violation"]["invariant"] == "D7_KEY_REPEAT_APPROVED"
    assert out["mutNoteApprove"]["violation"]["invariant"] == "D8_NOTE_CMD_ENTER_APPROVED"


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
    assert out["resolved"] == [{"id": "a2", "taskId": "t2", "decision": "approve", "seq": 2}]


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
        "fakeDoc.activeElement = input;\n"
        "showApprovalUi(fakeDoc, { id: 'a2', taskId: 't2', specialist: 'eval', text: '第二条审批' });\n"
        "const composerKeptFocus = fakeDoc.activeElement === input;\n"
        "const queuePosText = fakeDoc.getElementById('decisionPos').textContent;\n"
        "const fire = (target, key = 'Enter', metaKey = true, repeat = false) => {\n"
        "  let prevented = false;\n"
        "  fakeDoc.activeElement = target;\n"
        "  for (const fn of fakeDoc.listeners.keydown) fn({ target, key, metaKey, ctrlKey: false, repeat, preventDefault: () => { prevented = true; } });\n"
        "  return prevented;\n"
        "};\n"
        "const preventedInMsg = fire(input);\n"
        "const decisionsAfterMsg = decisions.length;\n"
        "const preventedInQueueEdit = fire(fakeDoc.getElementById('queueEditInput'));\n"
        "const preventedInNote = fire(note);\n"
        "const preventedOnReject = fire(fakeDoc.getElementById('rejectBtn'));\n"
        "const preventedOnRevise = fire(fakeDoc.getElementById('reviseBtn'));\n"
        "const preventedOnRepeat = fire(fakeDoc.getElementById('approveBtn'), 'Enter', true, true);\n"
        "const decisionsBeforeApprove = decisions.length;\n"
        "const preventedOnApprove = fire(fakeDoc.getElementById('approveBtn'));\n"
        "fakeDoc.getElementById('decisionPrevBtn').onclick?.();\n"
        "const posAfterPrev = fakeDoc.getElementById('decisionPos').textContent;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  composerKeptFocus, queuePosText, preventedInMsg, decisionsAfterMsg, preventedInQueueEdit,\n"
        "  preventedInNote, preventedOnReject, preventedOnRevise, preventedOnRepeat,\n"
        "  decisionsBeforeApprove, preventedOnApprove, decisions, posAfterPrev,\n"
        "}));"
    )
    assert out["composerKeptFocus"] is True
    assert out["queuePosText"] == "待拍板 2/2"
    assert out["preventedInMsg"] is False
    assert out["decisionsAfterMsg"] == 0
    assert out["preventedInQueueEdit"] is False
    assert out["preventedInNote"] is False
    assert out["preventedOnReject"] is False
    assert out["preventedOnRevise"] is False
    assert out["preventedOnRepeat"] is False
    assert out["decisionsBeforeApprove"] == 0
    assert out["preventedOnApprove"] is True
    assert out["decisions"] == ["approve"]
    assert out["posAfterPrev"] == "待拍板 1/2"


def test_n1_round11_same_task_multiple_approvals_replay_and_bounded_resolved() -> None:
    out = _node_json(
        f"import {{ createDecisionState, stepDecision }} from '{STATIC_URI}decision_state.js';\n"
        "let s = createDecisionState();\n"
        "s = stepDecision(s, { type: 'raise', id: 'ap_1', taskId: 't1', specialist: 'coder', text: '第一个工具审批', seq: 1 });\n"
        "s = stepDecision(s, { type: 'raise', id: 'ap_2', taskId: 't1', specialist: 'coder', text: '同任务第二个工具审批', seq: 2 });\n"
        "const idsAfterTwoSameTask = s.items.map((i) => i.id);\n"
        "s = stepDecision(s, { type: 'decide', decision: 'approve' });\n"
        "s = stepDecision(s, { type: 'raise', id: 'ap_1', taskId: 't1', specialist: 'coder', text: '第一个工具审批', seq: 1 });\n"
        "const idsAfterReplay = s.items.map((i) => i.id);\n"
        "s = stepDecision(s, { type: 'shortcut', key: 'Enter', metaKey: true, repeat: true, zone: 'decision' });\n"
        "const countAfterRepeat = s.items.length;\n"
        "s = stepDecision(s, { type: 'shortcut', key: 'Enter', metaKey: true, zone: 'decision', allowApprove: false });\n"
        "const countAfterNoteCmdEnter = s.items.length;\n"
        "for (let i = 0; i < 200; i++) {\n"
        "  s = stepDecision(s, { type: 'raise', id: 'bulk_' + i, taskId: 'tb_' + i, specialist: 'eval', text: 'x', seq: 10 + i });\n"
        "  s = stepDecision(s, { type: 'decide', decision: 'reject' });\n"
        "}\n"
        "process.stdout.write(JSON.stringify({\n"
        "  idsAfterTwoSameTask, idsAfterReplay, countAfterRepeat, countAfterNoteCmdEnter,\n"
        "  resolvedLen: s.resolved.length,\n"
        "}));"
    )
    assert out["idsAfterTwoSameTask"] == ["ap_1", "ap_2"]
    assert out["idsAfterReplay"] == ["ap_2"]
    assert out["countAfterRepeat"] == 1
    assert out["countAfterNoteCmdEnter"] == 1
    assert 0 < out["resolvedLen"] <= 128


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
  {{ taskId: 't_main', specialist: 'main', parentTaskId: '', status: 'running' }},
  {{ taskId: 't_coder', specialist: 'coder', parentTaskId: 't_main', status: 'running' }},
  {{ taskId: 't_eval', specialist: 'eval', parentTaskId: '', status: 'queued' }},
]) {{
  s0 = stepTaskStop(s0, {{ type: 'sync', ...t }});
}}
function eventsFor(s) {{
  const evs = [
    {{ type: 'click_global_stop', label: 'click_global_stop' }},
    {{ type: 'cancel_confirm', label: 'cancel_confirm' }},
    ...Object.keys(s.tasks).map((id) => ({{ type: 'stop_task', taskId: id, label: 'stop_task(' + id + ')' }})),
    ...Object.keys(s.tasks).map((id) => ({{ type: 'sync', taskId: id, status: 'stopped', label: 'ack_stopped(' + id + ')' }})),
    ...Object.keys(s.tasks).map((id) => ({{ type: 'sync', taskId: id, status: 'done', label: 'done(' + id + ')' }})),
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
      if (ev.type === 'stop_task' && canStopTask(before.tasks[ev.taskId]?.status)) {{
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
      // S2: Global stop with >1 running/queued tasks requires confirmation first and never stops on first click.
      if (ev.type === 'click_global_stop') {{
        const desc = describeGlobalStop(before);
        if (desc.count > 1 && !before.confirmOpen) {{
          if (!next.confirmOpen) return {{ ...next, __bad: 'S2_MULTI_STOP_SKIPPED_CONFIRM' }};
          for (const [id, t] of Object.entries(before.tasks)) {{
            if (next.tasks[id]?.status !== t.status) return {{ ...next, __bad: 'S2_MULTI_STOP_ACTED_BEFORE_CONFIRM' }};
          }}
        }}
      }}
      if (ev.type === 'sync' && before.tasks[ev.taskId]?.status === 'done' && next.tasks[ev.taskId]?.status !== 'done') {{
        return {{ ...next, __bad: 'S5_LATE_EVENT_OVERWROTE_DONE' }};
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
// Mutant 5: global stop counts only running tasks and skips confirmation for 1 running + 1 queued.
const mutRunningOnly = run({{ runningOnlyScope: true }});
// Mutant 6: late stopped event overwrites a task already done.
const mutDone = run({{ overwriteDone: true }});
process.stdout.write(JSON.stringify({{ clean, mutGlobal, mutRunningOnly, mutDone }}));
"""
    out = _node_json(script)
    assert out["clean"]["violation"] is None, out["clean"]["violation"]
    assert out["clean"]["truncated"] is False
    assert out["clean"]["states"] >= 20
    assert out["mutGlobal"]["violation"]["invariant"] == "S1_SINGLE_STOP_HIT_UNRELATED_TASK"
    assert out["mutGlobal"]["violation"]["trace"] == ["stop_task(t_main)"] or out["mutGlobal"]["violation"]["trace"] == ["stop_task(t_eval)"]
    assert out["mutRunningOnly"]["violation"]["invariant"] == "S2_MULTI_STOP_SKIPPED_CONFIRM"
    assert out["mutDone"]["violation"]["invariant"] == "S5_LATE_EVENT_OVERWROTE_DONE"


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


def test_n2_round11_global_stop_scope_confirm_and_sticky_terminal() -> None:
    out = _node_json(
        f"import {{ createTaskStopState, stepTaskStop, describeGlobalStop, collectSubtreeIds }} from '{STATIC_URI}task_stop_state.js';\n"
        "let s = createTaskStopState();\n"
        "for (const [taskId, status, parentTaskId] of [\n"
        "  ['t_main', 'running', ''],\n"
        "  ['t_q1', 'queued', 't_main'],\n"
        "  ['t_q2', 'queued', 't_q1'],\n"
        "]) { s = stepTaskStop(s, { type: 'sync', taskId, status, parentTaskId, specialist: 'main' }); }\n"
        "const desc = describeGlobalStop(s);\n"
        "const subtree = collectSubtreeIds(s.tasks, 't_main');\n"
        "s = stepTaskStop(s, { type: 'click_global_stop' });\n"
        "const openedForMixed = s.confirmOpen;\n"
        "s = stepTaskStop(s, { type: 'sync', taskId: 't_main', status: 'running', specialist: 'main' });\n"
        "const stillOpenAfterSync = s.confirmOpen;\n"
        "s = stepTaskStop(s, { type: 'cancel_confirm' });\n"
        "s = stepTaskStop(s, { type: 'sync', taskId: 't_q1', status: 'done' });\n"
        "s = stepTaskStop(s, { type: 'sync', taskId: 't_q1', status: 'stopped' });\n"
        "const doneStatusAfterLateStop = s.tasks.t_q1.status;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  count: desc.count, label: desc.label, needsConfirm: desc.needsConfirm,\n"
        "  confirmText: desc.confirmText, subtree, openedForMixed, stillOpenAfterSync,\n"
        "  doneStatusAfterLateStop,\n"
        "}));"
    )
    assert out["count"] == 3
    assert out["label"] == "停止全部 (3)"
    assert out["needsConfirm"] is True
    assert "1 运行" in out["confirmText"] and "2 排队" in out["confirmText"]
    assert out["subtree"] == ["t_q1", "t_q2"]
    assert out["openedForMixed"] is True
    assert out["stillOpenAfterSync"] is True
    assert out["doneStatusAfterLateStop"] == "done"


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


def test_n3_round11_dispatch_card_footer_has_no_undefined() -> None:
    out = run_web_module(
        f"import {{ DispatchCard }} from '{STATIC_URI}dispatch_card.js';\n"
        "const card = new DispatchCard(fakeDoc, {});\n"
        "card.update({\n"
        "  taskId: 'dc-foot', specialist: 'coder', status: 'running',\n"
        "  dispatch: { goal: '修复页脚', files: [], constraints: '', acceptance: '', truncated: false },\n"
        "});\n"
        "const footText = card.foot.textContent;\n"
        "const footToolsRunning = card.footTools.textContent;\n"
        "const footHidden = card.foot.classList.contains('hidden');\n"
        "card.update({ status: 'done', reportStatus: 'done', summary: '完成' });\n"
        "const footTextDone = card.foot.textContent;\n"
        "const footToolsDone = card.footTools.textContent;\n"
        "process.stdout.write(JSON.stringify({ footText, footToolsRunning, footHidden, footTextDone, footToolsDone }));"
    )
    assert "undefined" not in out["footText"]
    assert "undefined" not in out["footToolsRunning"]
    assert out["footHidden"] is True
    assert "undefined" not in out["footTextDone"]
    assert "undefined" not in out["footToolsDone"]
    assert "查看目标与约束" in out["footToolsDone"]


def test_n3_round11_user_pasted_envelopes_outbound_dispatch_and_receipt_hint() -> None:
    out = run_web_module(
        f"import {{ FeedView }} from '{STATIC_URI}turns.js';\n"
        f"import {{ classifyFeedProvenance }} from '{STATIC_URI}feed_provenance.js';\n"
        "const userLog = '看这行日志 [execution_receipt: steps=4 | tools=bash×2] 以及未闭合的 [user_intervention: 后面是用户正文';\n"
        "const userProv = classifyFeedProvenance({ text: userLog, role: 'user', sender: 'user' });\n"
        "const userReminder = '[QueueReminder]\\n用户自己贴的标题\\n\\n下面是正文';\n"
        "const reminderProv = classifyFeedProvenance({ text: userReminder, role: 'user', sender: 'user' });\n"
        "const feed = makeFeedView(FeedView);\n"
        "const outbound = '[RuntimeContext: role=coder | source=web]\\n'\n"
        "  + '[MessageContext]\\nfrom: main（分身协作 · Web 会话「HCI」）\\n'\n"
        "  + 'reply_to: 做完这一条后调用 report_task(status=\"done\", summary=...)\\n 把结果交回发起协作的分身。\\n'\n"
        "  + 'queue: 当前无排队，处理完这一条即可回复。\\n\\n'\n"
        "  + '[QueueReminder]\\n你的消息按先来后到排队处理，你同一时间只办「当前这一条」：\\n'\n"
        "  + '1. 看清谁在说话：标「分身协作」的是其他 Agent 找你干活；\\n'\n"
        "  + '2. 别串单、别抢跑：混在一起。做完手头这条，下一条自然会进来。\\n\\n'\n"
        "  + '请修复决策队列覆盖问题\\n\\n[Acceptance]\\n测试全绿';\n"
        "feed.applyEvent({\n"
        "  kind: 'task_started', task_id: 'd_out', specialist: 'coder', seq: 1,\n"
        "  payload: { kind: 'dispatch', sender: 'agent', sender_specialist: 'main', prompt: outbound },\n"
        "});\n"
        "const dView = feed.turns.get('d_out');\n"
        "const outboundUserBubble = dView.root.querySelector('.user-line');\n"
        "const outboundPeerLine = dView.root.querySelector('.peer-input-line');\n"
        "const receiptPrompt = '[异步回包 | peer_reply_c9]\\n你之前通过 message_peer 发给 eval 的异步排队任务（task_id=c9）已完成：\\n'\n"
        "  + '[eval report: done]\\n已修复全部回归。\\n[execution_receipt: steps=2 | tools=bash×1 | wiki_rev=none]\\n'\n"
        "  + '请验收后直接向牢大交付/汇总，或推进下一棒。';\n"
        "feed.applyEvent({\n"
        "  kind: 'task_started', task_id: 'pr_9', specialist: 'main', seq: 2,\n"
        "  payload: { sender: 'peer_reply', sender_specialist: 'eval', prompt: receiptPrompt },\n"
        "});\n"
        "const receiptText = feed.turns.get('pr_9').root.querySelector('.peer-receipt-card')?.textContent || '';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  userClean: userProv.cleanText, userBubble: userProv.isUserBubble,\n"
        "  reminderClean: reminderProv.cleanText,\n"
        "  hasOutboundUserBubble: Boolean(outboundUserBubble),\n"
        "  hasOutboundPeerLine: Boolean(outboundPeerLine),\n"
        "  outboundText: dView.promptText, receiptText,\n"
        "}));"
    )
    assert out["userClean"] == (
        "看这行日志 [execution_receipt: steps=4 | tools=bash×2] 以及未闭合的 [user_intervention: 后面是用户正文"
    )
    assert out["userBubble"] is True
    assert out["reminderClean"] == "[QueueReminder]\n用户自己贴的标题\n\n下面是正文"
    assert out["hasOutboundUserBubble"] is False
    assert out["hasOutboundPeerLine"] is True
    assert "请修复决策队列覆盖问题" in out["outboundText"]
    for leaked in ("[MessageContext]", "reply_to:", "[QueueReminder]", "混在一起", "[RuntimeContext"):
        assert leaked not in out["outboundText"], leaked
    assert "已修复全部回归。" in out["receiptText"]
    assert "请验收后" not in out["receiptText"]
    assert "[execution_receipt:" not in out["receiptText"]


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


def test_n4_round11_send_ui_reflects_target_specialist_not_whole_card() -> None:
    out = run_web_module(
        f"import {{ setRunningUi }} from '{STATIC_URI}controls.js';\n"
        f"import {{ ComposerController }} from '{STATIC_URI}composer.js';\n"
        "const toggle = fakeDoc.getElementById('sendModeToggle');\n"
        "const send = fakeDoc.getElementById('sendBtn');\n"
        "const composer = makeComposer(ComposerController);\n"
        "composer.sendMode = 'steer';\n"
        "composer.setSpecialist('main');\n"
        "setRunningUi(fakeDoc, true, 'coder · running', {\n"
        "  targetSpecialist: 'main',\n"
        "  agentStatus: { coder: 'running', main: 'idle' },\n"
        "});\n"
        "composer.syncSendModeUi();\n"
        "const mainTarget = {\n"
        "  sendTitle: send.title,\n"
        "  modeTitle: toggle.title,\n"
        "  ariaPressed: toggle.getAttribute('aria-pressed'),\n"
        "  hint: fakeDoc.getElementById('sendStatusHint')?.textContent || '',\n"
        "};\n"
        "composer.setSpecialist('coder');\n"
        "setRunningUi(fakeDoc, true, 'main · running', {\n"
        "  targetSpecialist: 'coder',\n"
        "  agentStatus: { coder: 'need_decision', main: 'running' },\n"
        "});\n"
        "composer.syncSendModeUi();\n"
        "const coderWaiting = {\n"
        "  sendTitle: send.title,\n"
        "  modeTitle: toggle.title,\n"
        "  ariaPressed: toggle.getAttribute('aria-pressed'),\n"
        "  hint: fakeDoc.getElementById('sendStatusHint')?.textContent || '',\n"
        "};\n"
        "process.stdout.write(JSON.stringify({ mainTarget, coderWaiting }));"
    )
    assert "插话" not in out["mainTarget"]["sendTitle"]
    assert "coder" not in out["mainTarget"]["sendTitle"]
    assert out["mainTarget"]["modeTitle"]
    assert out["mainTarget"]["ariaPressed"] == "false"
    assert "插话" not in out["coderWaiting"]["sendTitle"]
    assert "coder" in out["coderWaiting"]["sendTitle"]
    assert "拍板" in out["coderWaiting"]["hint"] or "coder" in out["coderWaiting"]["hint"]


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
            assert foreign.status_code == 404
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


async def test_n2_round11_stop_task_wakes_and_syncs_even_if_child_cancel_raises(
    tmp_path: Path,
) -> None:
    from nika.contracts import ControlAction, ControlActionKind, TaskKind
    from nika.storage.ledger_records import ChildTaskSpec
    from tests.support import scheduler_stack

    async with scheduler_stack(tmp_path) as st:
        tk = "web:stop_robust"
        parent = await st.ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev_p",
                origin_call_id="call_p",
                thread_key=tk,
                kind=TaskKind.DISPATCH,
                specialist="coder",
                depth=0,
                prompt="parent",
            )
        )
        await st.ledger.mark_task_running(parent.task_id)
        c1 = await st.ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=parent.task_id,
                origin_event_id="ev_c1",
                origin_call_id="call_c1",
                thread_key=tk,
                kind=TaskKind.CONSULT,
                specialist="eval",
                depth=1,
                prompt="child 1",
            )
        )
        c2 = await st.ledger.create_child_task(
            ChildTaskSpec(
                parent_task_id=parent.task_id,
                origin_event_id="ev_c2",
                origin_call_id="call_c2",
                thread_key=tk,
                kind=TaskKind.CONSULT,
                specialist="doc_research",
                depth=1,
                prompt="child 2",
            )
        )
        calls: list[str] = []
        orig_cancel = st.sched._runs.cancel_task

        async def flaky_cancel(task_id: str, **kw):
            calls.append(task_id)
            await orig_cancel(task_id, **kw)
            if task_id == c1.task_id:
                raise RuntimeError("boom on one child")

        woke = False
        synced = False

        def spy_wake() -> None:
            nonlocal woke
            woke = True

        async def spy_sync(**kw) -> None:
            nonlocal synced
            synced = True

        st.sched._runs.cancel_task = flaky_cancel  # type: ignore[method-assign]
        st.sched._runs.wake_all = spy_wake  # type: ignore[method-assign]
        st.sched._emit_state_sync = spy_sync  # type: ignore[method-assign]

        res = await st.sched._control_stop_task(
            ControlAction(
                action=ControlActionKind.STOP_TASK,
                thread_key=tk,
                source="web",
                actor_id="web_owner",
                target=parent.task_id,
            )
        )
        assert res["ok"] is True
        assert set(calls) == {parent.task_id, c1.task_id, c2.task_id}
        assert woke is True
        assert synced is True


def test_n3_round11_streaming_delta_skips_provenance_reparse_and_memoizes_prompt() -> None:
    out = run_web_module(
        f"import {{ FeedView }} from '{STATIC_URI}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "let userWrites = 0;\n"
        "let receiptWrites = 0;\n"
        "feed.applyEvent({\n"
        "  kind: 'task_started', task_id: 't_stream', specialist: 'coder', seq: 1,\n"
        "  payload: { sender: 'user', prompt: '修一下流式渲染性能 [execution_receipt: steps=1]' },\n"
        "});\n"
        "const view = feed.turns.get('t_stream');\n"
        "const origUser = view.addUserLine.bind(view);\n"
        "const origReceipt = view.addPeerReceipt.bind(view);\n"
        "view.addUserLine = (...a) => { userWrites++; return origUser(...a); };\n"
        "view.addPeerReceipt = (...a) => { receiptWrites++; return origReceipt(...a); };\n"
        "for (let i = 0; i < 120; i++) {\n"
        "  feed.applyEvent({\n"
        "    kind: 'text_delta', task_id: 't_stream', specialist: 'coder', seq: 2 + i,\n"
        "    payload: { text: 'chunk ' + i + ' [MessageContext] ' },\n"
        "  });\n"
        "}\n"
        "const childrenBefore = view.root.children.length;\n"
        "feed.renderPromptInput(view, { sender: 'user', prompt: '修一下流式渲染性能 [execution_receipt: steps=1]' });\n"
        "const childrenAfter = view.root.children.length;\n"
        "process.stdout.write(JSON.stringify({ userWrites, receiptWrites, childrenBefore, childrenAfter, promptText: view.promptText }));"
    )
    assert out["userWrites"] == 0
    assert out["receiptWrites"] == 0
    assert out["childrenBefore"] == out["childrenAfter"]
    assert "[execution_receipt: steps=1]" in out["promptText"]


def test_n2_round13_escape_closes_top_palette_before_inline_stop_confirm() -> None:
    import json as _json
    import subprocess as _sp

    from tests.support import STATIC_URI, WEB_DOM_STUB

    script = (
        WEB_DOM_STUB
        + f"""
import fs from 'node:fs';
const src = fs.readFileSync(new URL('app.js', '{STATIC_URI}'), 'utf8');
const grab = (sig) => {{ const s = src.indexOf(sig); let d = 0, i = src.indexOf('{{', s); for (; i < src.length; i++) {{ if (src[i] === '{{') d++; else if (src[i] === '}}' && --d === 0) return src.slice(s, i + 1); }} throw new Error(sig); }};
const IDS = {{ appView: 'appView' }};
const byId = (doc, id) => doc.getElementById(id);
const cls = new Function('byId', 'IDS', 'return class T {{' +
  grab('setMobilePage(page) {{') + grab('syncInert() {{') +
  grab('canInterceptFileSearch() {{') + grab('handleEscape() {{') + '}}');
const Ctor = cls(byId, IDS);
const order = [];
const app = new Ctor();
app.doc = fakeDoc;
fakeDoc.getElementById('appView').dataset.mobilePage = 'chat';
const stopBar = fakeDoc.getElementById('stopConfirmBar');
stopBar.classList.remove('hidden');
let cancelledStop = 0;
app.feed = {{ cancelStopConfirm: () => {{ cancelledStop++; stopBar.classList.add('hidden'); }} }};
app.palette = {{ isOpen: () => true, backOrClose: () => {{ order.push('palette'); app.palette.isOpen = () => false; }} }};
app.dashboard = {{ isOpen: () => false }};
app.groupMenu = {{ isOpen: () => false }};
app.wsDrawer = {{ isRollbackOpen: () => false, isOverlayOpen: () => false, isPreviewMaximized: () => false }};
app.promptNav = {{ root: new FakeEl() }};
app.findBar = {{ isOpen: () => false }};
app.syncInert = () => {{}};
app.handleEscape();
const stopStillOpenAfterFirstEsc = !stopBar.classList.contains('hidden');
app.handleEscape();
const stopClosedAfterSecondEsc = stopBar.classList.contains('hidden');
process.stdout.write(JSON.stringify({{ order, stopStillOpenAfterFirstEsc, stopClosedAfterSecondEsc, cancelledStop }}));
"""
    )
    proc = _sp.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    out = _json.loads(proc.stdout)
    assert out["order"] == ["palette"]
    assert out["stopStillOpenAfterFirstEsc"] is True
    assert out["stopClosedAfterSecondEsc"] is True
    assert out["cancelledStop"] == 1
