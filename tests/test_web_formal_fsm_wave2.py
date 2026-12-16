"""Wave 2 formal BFS + integration tests for Domain 4 (Composer/Shell) and Domain 5 (SSE/Turns)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
STATIC = (ROOT / "src" / "nika" / "web" / "static").as_uri() + "/"
REPRO_WAVE2_JS = r"""const ROOT = process.argv[2] || '/root/.cache/nika-ui-formal-fix2/src/nika/web/static';
const S = 'file://' + ROOT + '/';
const { ComposerController } = await import(S + 'composer.js');
const { ThreadSession } = await import(S + 'session.js');
const { FeedView } = await import(S + 'turns.js');
const { QueueBar } = await import(S + 'queue_bar.js');
const { bindGlobalUi } = await import(S + 'controls.js');
const { SlashSkillCatalog } = await import(S + 'slash_skills.js');

function makeDoc() {
  const listeners = new Map();
  const mk = (tag = 'div') => ({
    tagName: tag.toUpperCase(), children: [], parentNode: null, dataset: {}, style: {}, value: '',
    _text: '', _innerHTML: '', attrs: {}, disabled: false, scrollTop: 0, scrollHeight: 1000, clientHeight: 400,
    listeners: new Map(),
    classList: { _s: new Set(), add(...c){c.forEach(x=>this._s.add(x));}, remove(...c){c.forEach(x=>this._s.delete(x));}, contains(c){return this._s.has(c);}, toggle(c,f){if(f===undefined)f=!this._s.has(c); if(f)this._s.add(c); else this._s.delete(c); return f;} },
    get className(){ return [...this.classList._s].join(' '); }, set className(v){ this.classList._s = new Set(String(v).split(/\s+/).filter(Boolean)); },
    get textContent(){ return this._text + this.children.map(c=>c.textContent||'').join(''); }, set textContent(v){ this._text = String(v??''); this.children = []; },
    get innerHTML(){ return this._innerHTML; }, set innerHTML(v){ this._innerHTML = v; this.children = []; },
    get ownerDocument(){ return doc; },
    appendChild(c){ if(c.parentNode)c.parentNode.removeChild(c); c.parentNode=this; this.children.push(c); return c; },
    append(...cs){ cs.forEach(c=>this.appendChild(c)); },
    removeChild(c){ this.children = this.children.filter(x=>x!==c); c.parentNode=null; return c; },
    insertBefore(c, ref){ if(c.parentNode)c.parentNode.removeChild(c); c.parentNode=this; const i=ref?this.children.indexOf(ref):-1; if(i<0)this.children.push(c); else this.children.splice(i,0,c); return c; },
    replaceChild(n, o){ const i=this.children.indexOf(o); if(i>=0)this.children[i]=n; n.parentNode=this; o.parentNode=null; return o; },
    replaceChildren(...cs){ this.children=[]; cs.forEach(c=>this.appendChild(c)); },
    remove(){ this.parentNode?.removeChild(this); },
    setAttribute(k,v){ this.attrs[k]=String(v); }, getAttribute(k){ return this.attrs[k]??null; },
    addEventListener(t,fn){ this.listeners.set(t,fn); }, removeEventListener(){},
    focus(){ doc.activeElement = this; }, select(){}, setSelectionRange(){}, setRangeText(){},
    querySelector(){ return null; }, querySelectorAll(){ return []; }, closest(){ return null; },
  });
  const ids = new Map();
  const doc = {
    activeElement: null, body: mk('body'), createElement: mk, createTextNode: (t)=>({textContent:t}),
    getElementById(id){ if(!ids.has(id)){ const e=mk('div'); e.id=id; ids.set(id,e); } return ids.get(id); },
    addEventListener(t,fn){ if(!listeners.has(t))listeners.set(t,[]); listeners.get(t).push(fn); },
    fire(t,e={}){ e.preventDefault??=()=>{e.defaultPrevented=true;}; e.stopPropagation??=()=>{e.stopped=true;}; for(const fn of listeners.get(t)||[]) fn(e); return e; },
    querySelectorAll(){ return []; },
  };
  for (const id of ['msgInput','blockCursor','attBar','specSel','mSpecSel','wsBtn','wsInput','mWsInput','fileInput','sendModeToggle','appView','dropOverlay','decisionBar','queueBar','refBar','mentionMenu']) doc.getElementById(id);
  doc.getElementById('specSel').value = 'main';
  return doc;
}
const results = {};

// W1: cold-start slash await draft wipe
{
  const doc = makeDoc(); const inp = doc.getElementById('msgInput');
  let releaseSlash; const gate = new Promise(r => { releaseSlash = r; });
  const c = new ComposerController(doc, {
    currentThread: () => 'web:a', hasTurns: () => false, closePalette(){}, setMobilePage(){},
    onSlashInput(){}, notify(){}, slashCommands: () => [{ cmd: '/agent', run(){} }],
    slashSkillsReady: () => gate,
    api: async () => ({ ok: true, json: async () => ({ ok: true }) }),
  });
  inp.value = '/agent coder';
  const p = c.submit('web:a', () => true);
  inp.value = '等待期间写的下一条重要草稿';
  releaseSlash();
  await p;
  results.W1_slash_draft_after_await = inp.value; // want '等待期间写的下一条重要草稿'
}

// W2: in-flight second Enter swallowed
{
  const doc = makeDoc(); const inp = doc.getElementById('msgInput');
  const posted = []; let releasePost; const gate = new Promise(r => { releasePost = r; });
  const c = new ComposerController(doc, {
    currentThread: () => 'web:a', hasTurns: () => false, closePalette(){}, setMobilePage(){},
    onSlashInput(){}, notify(){}, onSent(){}, onSettled(){},
    api: async (u, o) => { posted.push(JSON.parse(o.body).text); await gate; return { ok: true, status: 200, json: async () => ({ ok: true, task_id: 't'+posted.length }) }; },
  });
  inp.value = '消息A';
  const p1 = c.submit('web:a', () => true);
  await new Promise(r => setTimeout(r, 10));
  inp.value = '消息B';
  const p2 = c.submit('web:a', () => true);
  releasePost();
  await Promise.all([p1, p2]);
  results.W2_inflight_second_enter_posted = posted; // want ['消息A', '消息B']
}

// W3: /wish empty args prefill wiped
{
  const doc = makeDoc(); const inp = doc.getElementById('msgInput');
  const c = new ComposerController(doc, {
    currentThread: () => 'web:a', hasTurns: () => false, closePalette(){}, setMobilePage(){},
    onSlashInput(){}, notify(){}, api: async () => ({ ok: true, json: async () => ({ ok: true }) }),
  });
  inp.value = '/wish';
  await c.submit('web:a', () => true);
  results.W3_wish_prefill = inp.value; // want '/wish '
}

// W4: 413 upload bare send + W5: upload await route contamination
{
  const doc = makeDoc(); const inp = doc.getElementById('msgInput');
  let posted = null;
  const c = new ComposerController(doc, {
    currentThread: () => 'web:a', hasTurns: () => false, closePalette(){}, setMobilePage(){},
    onSlashInput(){}, notify(){}, onSent(){}, onSettled(){},
    api: async (u, o) => {
      if (u === '/api/attachments') return { ok: false, status: 413, json: async () => ({}) };
      posted = JSON.parse(o.body); return { ok: true, status: 200, json: async () => ({ ok: true, task_id: 't1' }) };
    },
  });
  await c.uploadFiles([{ name: 'big.png' }], 'web:a');
  inp.value = 'analyze image';
  await c.submit('web:a', () => true);
  results.W4_413_bare_post = posted; // want null

  posted = null;
  let releaseUp;
  const c2 = new ComposerController(doc, {
    currentThread: () => 'web:A', hasTurns: () => false, closePalette(){}, setMobilePage(){},
    onSlashInput(){}, notify(){}, onSent(){}, onSettled(){},
    api: async (u, o) => {
      if (u === '/api/attachments') { await new Promise(r => { releaseUp = r; }); return { ok: true, status: 200, json: async () => ({ attachment_id: 'a1', filename: 'x.png' }) }; }
      posted = { url: u, body: JSON.parse(o.body) }; return { ok: true, status: 200, json: async () => ({ ok: true, task_id: 't1' }) };
    },
  });
  c2.setSpecialist('main'); c2.setWorkspace('repoA');
  const up = c2.uploadFiles([{ name: 'x.png' }], 'web:A');
  await new Promise(r => setTimeout(r, 5));
  inp.value = 'hello A';
  const sub = c2.submit('web:A', () => false);
  c2.setSpecialist('coder'); c2.setWorkspace('repoB');
  releaseUp();
  await up; await sub;
  results.W5_route_snapshot = posted ? { specialist: posted.body.specialist, workspace: posted.body.workspace } : null; // want main / repoA
}

// W6: queue edit Cmd+Enter approves decision
{
  const doc = makeDoc();
  doc.body.append(doc.getElementById('appView'), doc.getElementById('decisionBar'));
  let decided = null;
  bindGlobalUi(doc, { addEventListener(){} }, { onDecide: (d) => { decided = d; } });
  const qb = new QueueBar(doc, { currentThread: () => 'web:1', api: async () => ({ ok: true, json: async () => ({ ok: true }) }) });
  qb.items = [{ task_id: 'q1', prompt: 'queued' }]; qb.editing.add('q1'); qb.render();
  const editInput = qb.editRows.get('q1').children[1].children[0];
  const e = { key: 'Enter', ctrlKey: true, shiftKey: false, target: editInput, preventDefault(){this.defaultPrevented=true;}, stopPropagation(){this.stopped=true;} };
  editInput.onkeydown(e);
  if (!e.stopped) doc.fire('keydown', e);
  results.W6_queue_cmd_enter_decided = decided; // want null
}

// W7: dropOverlay stuck + W8: repeated unknown slash refetch
{
  const doc = makeDoc();
  const overlay = doc.getElementById('dropOverlay'); overlay.classList.add('hidden');
  bindGlobalUi(doc, { addEventListener(){} }, { onDropFiles(){}, onEscape(){} });
  doc.fire('dragenter', { dataTransfer: { types: ['Files'] } });
  doc.fire('dragenter', { dataTransfer: { types: ['Files'] } });
  doc.fire('dragleave', { relatedTarget: null });
  const afterLeaveWin = !overlay.classList.contains('hidden');
  doc.fire('keydown', { key: 'Escape' });
  results.W7_drop_overlay_stuck = afterLeaveWin || !overlay.classList.contains('hidden'); // want false

  let calls = 0;
  const cat = new SlashSkillCatalog({ api: async () => { calls++; return { ok: true, json: async () => ({ ok: true, skills: [{ name: 'review' }] }) }; }, getRole: () => 'main' });
  await cat.ready();
  const c0 = calls;
  await cat.ensureSkill('hlep');
  await cat.ensureSkill('hlep');
  results.W8_unknown_slash_extra_fetches = calls - c0; // want <= 1 (fresh cache miss checked once, not evicting)
}

// W9: SSE out-of-order/duplicate/gap monotonicity
{
  const seen = [];
  let src = null;
  const s = new ThreadSession({
    fetchImpl: async () => ({ ok: true, json: async () => ({ latest_seq: 100, turns: [], events: [] }) }),
    eventSourceFactory: (url) => { src = { url, close(){}, onopen:null, onmessage:null, onerror:null }; return src; },
  });
  s.open('web:1', { onHistory(){}, onEvent(ev){ seen.push(ev.seq); }, onConnState(){}, onError(){} });
  await new Promise(r => setTimeout(r, 10));
  for (const seq of [103, 101, 103, 150]) src.onmessage({ data: JSON.stringify({ seq, kind: 'state_sync', payload: {} }) });
  results.W9_sse_applied_seqs = seen; // want [103, 150]
}

// W10: optimistic turn order + W11: cron hijacks resume + W12: terminal regression
{
  const doc = makeDoc();
  const feed = new FeedView(doc, doc.createElement('div'), new Proxy({ activeAgent: () => 'main', bootStarters: () => [] }, { get: (t,k)=>t[k]??(()=>{}) }));
  feed.reset();
  feed.appendUserMessage('user prompt', 't_u', { specialist: 'main', sessionId: 's1' });
  feed.applyEvent({ seq: 50, kind: 'task_started', task_id: 't_bg', specialist: 'main', session_id: 's1', payload: { prompt: 'bg' } });
  feed.applyEvent({ seq: 40, kind: 'task_started', task_id: 't_u', specialist: 'main', session_id: 's1', payload: { prompt: 'user prompt' } });
  results.W10_turn_order = feed.inner.children.map(el => el.dataset?.taskId); // want ['t_u', 't_bg']

  feed.applyEvent({ seq: 60, kind: 'state_sync', task_id: 't_dec', specialist: 'main', session_id: 's1', payload: { state: 'decided', decision: 'approve' } });
  feed.applyEvent({ seq: 61, kind: 'task_started', task_id: 't_cron', specialist: 'main', session_id: 's1', payload: { kind: 'cron', prompt: 'cron tick' } });
  results.W11_cron_merged = feed.turns.get('t_cron') === feed.turns.get('t_dec'); // want false

  feed.applyEvent({ seq: 70, kind: 'final', task_id: 't_fin', specialist: 'main', session_id: 's1', payload: { text: 'done' } });
  const wasTerminal = feed.turns.get('t_fin')?.terminal;
  feed.applyEvent({ seq: 71, kind: 'state_sync', task_id: 't_fin', specialist: 'main', session_id: 's1', payload: { state: 'running' } });
  results.W12_terminal_regressed = wasTerminal && !feed.turns.get('t_fin')?.terminal; // want false
}
console.log(JSON.stringify(results, null, 2));
"""


def run_node(body: str) -> Any:
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", body],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_bfs_composer_state_zero_violations() -> None:
    out = run_node(
        f"import {{ COMPOSER_INITIAL, stepComposer, stepComposerOld, stepComposerWave2Old }} from '{STATIC}composer_state.js';\n"
        "const events = [\n"
        "  ...['A', 'B', '/cmd', '/wish', ''].map((text) => ({ type: 'Enter', text })),\n"
        "  ...['A', 'B', ''].map((text) => ({ type: 'TypeDraft', text })),\n"
        "  { type: 'SwitchSpecialist', spec: 'main' },\n"
        "  { type: 'SwitchSpecialist', spec: 'coder' },\n"
        "  { type: 'StartUpload' },\n"
        "  ...['handled', 'prefill', 'unknown', 'passthrough'].map((outcome) => ({ type: 'SlashResolve', outcome })),\n"
        "  { type: 'UploadSettle', ok: true },\n"
        "  { type: 'UploadSettle', ok: false },\n"
        "  { type: 'PostSend' },\n"
        "  { type: 'PostSettle' },\n"
        "];\n"
        "const explore = (step) => {\n"
        "  const key = (s) => JSON.stringify(s);\n"
        "  const seen = new Map([[key(COMPOSER_INITIAL), COMPOSER_INITIAL]]);\n"
        "  const queue = [COMPOSER_INITIAL];\n"
        "  const bad = { draftWiped: 0, barePost: 0, swallowedSubmit: 0, routeContaminated: 0, slashPrefillLost: 0, outOfOrderAfterFail: 0 };\n"
        "  let everQueued = false;\n"
        "  let head = 0;\n"
        "  while (head < queue.length && seen.size < 60000) {\n"
        "    const s = queue[head++];\n"
        "    for (const k of Object.keys(bad)) if (s[k]) bad[k]++;\n"
        "    if (s.outbox.length > 0) everQueued = true;\n"
        "    for (const e of events) {\n"
        "      const n = step(s, e);\n"
        "      const k = key(n);\n"
        "      if (!seen.has(k)) { seen.set(k, n); queue.push(n); }\n"
        "    }\n"
        "  }\n"
        "  return { states: seen.size, bad, everQueued };\n"
        "};\n"
        "const oldRes = explore(stepComposerOld);\n"
        "const newRes = explore(stepComposer);\n"
        "const w2OldRes = explore(stepComposerWave2Old);\n"
        "// Targeted regression traces:\n"
        "// 1. /wish empty prefill preserved in NEW, wiped in OLD\n"
        "const wishNew = stepComposer(stepComposer(COMPOSER_INITIAL, { type: 'Enter', text: '/wish' }), { type: 'SlashResolve', outcome: 'prefill' });\n"
        "const wishOld = stepComposerOld(stepComposerOld(COMPOSER_INITIAL, { type: 'Enter', text: '/wish' }), { type: 'SlashResolve', outcome: 'prefill' });\n"
        "// 2. Slash await draft typed mid-flight survives in NEW, wiped in OLD\n"
        "let sN = stepComposer(COMPOSER_INITIAL, { type: 'Enter', text: '/cmd' });\n"
        "sN = stepComposer(sN, { type: 'TypeDraft', text: 'B' });\n"
        "sN = stepComposer(sN, { type: 'SlashResolve', outcome: 'handled' });\n"
        "// 3. In-flight Enter A -> Enter B -> Enter B dedups queued B\n"
        "let qN = stepComposer(COMPOSER_INITIAL, { type: 'Enter', text: 'A' });\n"
        "qN = stepComposer(qN, { type: 'Enter', text: 'B' });\n"
        "qN = stepComposer(qN, { type: 'Enter', text: 'B' });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  oldRes, newRes, w2OldRes, wishNew: wishNew.input, wishOld: wishOld.input,\n"
        "  slashDraftNew: sN.input, queuedLenAfterDup: qN.outbox.length,\n"
        "}));\n"
    )
    assert out["newRes"]["states"] > 100
    assert out["newRes"]["everQueued"] is True
    assert out["newRes"]["bad"] == {
        "draftWiped": 0,
        "barePost": 0,
        "swallowedSubmit": 0,
        "routeContaminated": 0,
        "slashPrefillLost": 0,
        "outOfOrderAfterFail": 0,
    }
    assert out["w2OldRes"]["bad"]["slashPrefillLost"] > 0
    assert out["w2OldRes"]["bad"]["barePost"] > 0
    assert out["w2OldRes"]["bad"]["outOfOrderAfterFail"] > 0
    assert out["oldRes"]["bad"]["draftWiped"] > 0
    assert out["oldRes"]["bad"]["barePost"] > 0
    assert out["oldRes"]["bad"]["swallowedSubmit"] > 0
    assert out["oldRes"]["bad"]["routeContaminated"] > 0
    assert out["wishNew"] == "/wish "
    assert out["wishOld"] == ""
    assert out["slashDraftNew"] == "B"
    assert out["queuedLenAfterDup"] == 1


def test_bfs_session_gate_zero_violations() -> None:
    out = run_node(
        f"import {{ SESSION_INITIAL, stepSession, stepSessionOld, stepSessionWave2Old, shouldAcceptSseSeq, canAdoptResumeParent }} from '{STATIC}session_state.js';\n"
        "const seqs = [1, 2, 3, 40, 103, 101, 0, -1, 'oops'];\n"
        "const events = [\n"
        "  ...seqs.map((seq) => ({ type: 'SseFrame', seq, kind: 'running' })),\n"
        "  ...seqs.map((seq) => ({ type: 'SseFrame', seq, kind: 'done' })),\n"
        "  { type: 'ApproveDecision', taskId: 'T1', specialist: 'main' },\n"
        "  { type: 'SameTaskResume', taskId: 'T1' },\n"
        "  { type: 'AdvanceTime', deltaMs: 1000 },\n"
        "  { type: 'AdvanceTime', deltaMs: 20000 },\n"
        "  { type: 'NewTask', taskId: 'T2', kind: 'ingress', specialist: 'main', prompt: 'brand new question' },\n"
        "  { type: 'StateEcho', taskId: 'T1' },\n"
        "  { type: 'NewTask', taskId: 'T3', kind: 'ingress', specialist: 'main', prompt: '[Decision from web: ]' },\n"
        "  { type: 'NewTask', taskId: 'T3', kind: 'ingress', specialist: 'main', prompt: '[Decision from web: ]', originEventId: 'decide:web:T1:ap1' },\n"
        "  { type: 'NewTask', taskId: 'T3', kind: '', specialist: 'main', prompt: '' },\n"
        "  { type: 'NewTask', taskId: 'T4', kind: 'ingress', specialist: 'main', prompt: 'mapped', explicitMapped: true },\n"
        "  { type: 'NewTask', taskId: 'T5', kind: 'ingress', specialist: 'main', parentTaskId: 'T1' },\n"
        "  { type: 'NewTask', taskId: 'T6', kind: 'cron', specialist: 'main' },\n"
        "  { type: 'NewTask', taskId: 'T7', kind: 'watch', specialist: 'main' },\n"
        "  { type: 'NewTask', taskId: 'T8', kind: 'peer_reply', specialist: 'main' },\n"
        "  { type: 'NewTask', taskId: 'T9', kind: 'ingress', specialist: 'coder', prompt: 'other agent' },\n"
        "];\n"
        "const explore = (step) => {\n"
        "  const key = (s) => JSON.stringify(s);\n"
        "  const seen = new Map([[key(SESSION_INITIAL), SESSION_INITIAL]]);\n"
        "  const queue = [SESSION_INITIAL];\n"
        "  const bad = { terminalRegressed: 0, cronMerged: 0, independentHijacked: 0, forgedPromptMerged: 0, latchEatenByEcho: 0, seqRegress: 0 };\n"
        "  let head = 0;\n"
        "  while (head < queue.length && seen.size < 100000) {\n"
        "    const s = queue[head++];\n"
        "    for (const k of ['terminalRegressed', 'cronMerged', 'independentHijacked', 'forgedPromptMerged', 'latchEatenByEcho']) if (s[k]) bad[k]++;\n"
        "    for (const e of events) {\n"
        "      const n = step(s, e);\n"
        "      if (n.appliedSeq < s.appliedSeq) bad.seqRegress++;\n"
        "      const k = key(n);\n"
        "      if (!seen.has(k)) { seen.set(k, n); queue.push(n); }\n"
        "    }\n"
        "  }\n"
        "  return { states: seen.size, bad };\n"
        "};\n"
        "const oldRes = explore(stepSessionOld);\n"
        "const newRes = explore(stepSession);\n"
        "const w2OldRes = explore(stepSessionWave2Old);\n"
        "// Exact FAIL-1 trace: T1 approve -> T1 resumes in-place & finishes -> 1s later independent T2\n"
        "let sN = stepSession(SESSION_INITIAL, { type: 'ApproveDecision', taskId: 'T1', specialist: 'main' });\n"
        "sN = stepSession(sN, { type: 'SameTaskResume', taskId: 'T1' });\n"
        "sN = stepSession(sN, { type: 'AdvanceTime', deltaMs: 1000 });\n"
        "sN = stepSession(sN, { type: 'NewTask', taskId: 'T2', kind: 'ingress', specialist: 'main', prompt: 'brand new question' });\n"
        "const parentGate = canAdoptResumeParent({ awaiting: { taskId: 'T1', spec: 'main', decidedAt: 1000 }, payloadKind: 'ingress', parentTaskId: 'T1', specialist: 'main', now: 2000 });\n"
        "const wrongParent = canAdoptResumeParent({ awaiting: { taskId: 'T1', spec: 'main', decidedAt: 1000 }, payloadKind: 'ingress', parentTaskId: 'T9', specialist: 'main', prompt: 'hi', now: 2000 });\n"
        "const wrongSpec = canAdoptResumeParent({ awaiting: { taskId: 'T1', spec: 'main', decidedAt: 1000 }, payloadKind: 'ingress', specialist: 'coder', now: 2000 });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  oldRes, newRes, w2OldRes, t2Independent: sN.turnIds.includes('T2'), latchCleared: sN.awaitingTask === '',\n"
        "  parentGate, wrongParent, wrongSpec,\n"
        "}));\n"
    )
    assert out["newRes"]["states"] > 50
    assert out["newRes"]["bad"] == {
        "terminalRegressed": 0,
        "cronMerged": 0,
        "independentHijacked": 0,
        "forgedPromptMerged": 0,
        "latchEatenByEcho": 0,
        "seqRegress": 0,
    }
    assert out["w2OldRes"]["bad"]["forgedPromptMerged"] > 0
    assert out["w2OldRes"]["bad"]["latchEatenByEcho"] > 0
    assert out["w2OldRes"]["bad"]["independentHijacked"] > 0
    assert out["oldRes"]["bad"]["independentHijacked"] > 0
    assert out["t2Independent"] is True
    assert out["latchCleared"] is True
    assert out["parentGate"] is True
    assert out["wrongParent"] is False
    assert out["wrongSpec"] is False


def test_composer_fifo_upload_gate_and_route_snapshot(tmp_path: Path) -> None:
    script = tmp_path / "repro.mjs"
    script.write_text(REPRO_WAVE2_JS, encoding="utf-8")
    proc = subprocess.run(
        ["node", str(script), str(ROOT / "src" / "nika" / "web" / "static")],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["W1_slash_draft_after_await"] == "等待期间写的下一条重要草稿"
    assert out["W2_inflight_second_enter_posted"] == ["消息A", "消息B"]
    assert out["W3_wish_prefill"] == "/wish "
    assert out["W4_413_bare_post"] is None
    assert out["W5_route_snapshot"] == {"specialist": "main", "workspace": "repoA"}
    assert out["W6_queue_cmd_enter_decided"] is None
    assert out["W7_drop_overlay_stuck"] is False
    assert out["W9_sse_applied_seqs"] == [103, 150]
    assert out["W10_turn_order"] == ["t_u", "t_bg"]


def test_turns_resume_parent_rejects_cron_and_terminal_no_regress() -> None:
    out = run_node(
        f"import {{ FeedView }} from '{STATIC}turns.js';\n"
        "const mk = (t='div') => ({\n"
        "  tagName: t.toUpperCase(), children: [], parentNode: null, dataset: {}, style: {}, value: '', _t: '',\n"
        "  classList: { s: new Set(), add(...c){c.forEach(x=>this.s.add(x));}, remove(...c){c.forEach(x=>this.s.delete(x));}, contains(c){return this.s.has(c);}, toggle(c,f){if(f===undefined)f=!this.s.has(c); if(f)this.s.add(c); else this.s.delete(c);} },\n"
        "  get textContent(){return this._t;}, set textContent(v){this._t=String(v??'');},\n"
        "  set innerHTML(v){this.children=[];}, get innerHTML(){return '';},\n"
        "  appendChild(c){if(c.parentNode)c.parentNode.removeChild(c); c.parentNode=this; this.children.push(c); return c;},\n"
        "  append(...cs){cs.forEach(c=>this.appendChild(c));}, removeChild(c){this.children=this.children.filter(x=>x!==c); c.parentNode=null; return c;},\n"
        "  insertBefore(c,r){if(c.parentNode)c.parentNode.removeChild(c); c.parentNode=this; const i=r?this.children.indexOf(r):-1; if(i<0)this.children.push(c); else this.children.splice(i,0,c); return c;},\n"
        "  remove(){this.parentNode?.removeChild(this);}, setAttribute(){}, getAttribute(){return null;}, addEventListener(){},\n"
        "  querySelector(){return null;}, querySelectorAll(){return [];}, focus(){}, select(){},\n"
        "});\n"
        "const doc = { createElement: mk, createTextNode: (t)=>({textContent:t}), getElementById: () => null, body: mk() };\n"
        "const feed = new FeedView(doc, mk(), new Proxy({ activeAgent: () => 'main', bootStarters: () => [] }, { get: (t,k)=>t[k]??(()=>{}) }));\n"
        "feed.reset();\n"
        "feed.applyEvent({ seq: 10, kind: 'task_started', task_id: 't_dec', specialist: 'main', session_id: 's1', payload: { kind: 'ingress', prompt: 'question' } });\n"
        "feed.applyEvent({ seq: 11, kind: 'state_sync', task_id: 't_dec', specialist: 'main', session_id: 's1', payload: { state: 'decided', decision: 'approve' } });\n"
        "feed.applyEvent({ seq: 12, kind: 'task_started', task_id: 't_cron', specialist: 'main', session_id: 's1', payload: { kind: 'cron', prompt: 'cron tick' } });\n"
        "feed.applyEvent({ seq: 13, kind: 'task_started', task_id: 't_watch', specialist: 'main', session_id: 's1', payload: { kind: 'watch', prompt: 'watch tick' } });\n"
        "feed.applyEvent({ seq: 14, kind: 'task_started', task_id: 't_res', specialist: 'main', session_id: 's1', payload: { kind: 'ingress', prompt: '[Decision from web: ]', origin_event_id: 'decide:web:t_dec:ap1' } });\n"
        "feed.applyEvent({ seq: 15, kind: 'final', task_id: 't_res', specialist: 'main', session_id: 's1', payload: { text: 'done' } });\n"
        "feed.applyEvent({ seq: 16, kind: 'task_started', task_id: 't_t2', specialist: 'main', session_id: 's1', payload: { kind: 'ingress', prompt: '独立新问题' } });\n"
        "feed.applyEvent({ seq: 20, kind: 'final', task_id: 't_fin', specialist: 'main', session_id: 's1', payload: { text: 'ok' } });\n"
        "feed.applyEvent({ seq: 21, kind: 'state_sync', task_id: 't_fin', specialist: 'main', session_id: 's1', payload: { state: 'running' } });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  cronHijack: feed.turns.get('t_cron') === feed.turns.get('t_dec'),\n"
        "  watchHijack: feed.turns.get('t_watch') === feed.turns.get('t_dec'),\n"
        "  ingressAdopted: feed.turns.get('t_res') === feed.turns.get('t_dec'),\n"
        "  t2Independent: feed.turns.get('t_t2') !== feed.turns.get('t_dec'),\n"
        "  finTerminal: feed.turns.get('t_fin')?.terminal,\n"
        "}));\n"
    )
    assert out["cronHijack"] is False
    assert out["watchHijack"] is False
    assert out["ingressAdopted"] is True
    assert out["t2Independent"] is True
    assert out["finTerminal"] is True


def test_shell_ime_drop_overlay_fresh_skills_and_plan_queue() -> None:
    from tests.support import run_web_module

    out = run_web_module(
        f"import {{ ComposerController }} from '{STATIC}composer.js';\n"
        + f"import {{ bindGlobalUi, isImeComposing }} from '{STATIC}controls.js';\n"
        + f"import {{ SlashSkillCatalog }} from '{STATIC}slash_skills.js';\n"
        + f"import {{ PromptNavigator }} from '{STATIC}prompt_nav.js';\n"
        + "const imeOk = isImeComposing({ isComposing: true })\n"
        + "  && isImeComposing({ keyCode: 229 })\n"
        + "  && !isImeComposing({ key: 'Enter', keyCode: 13 });\n"
        + "fakeDoc.listeners = {}; fakeDoc.addEventListener = (t, fn) => (fakeDoc.listeners[t] ||= []).push(fn);\n"
        + "const overlay = fakeDoc.getElementById('dropOverlay');\n"
        + "overlay.classList.add('hidden');\n"
        + "const appView = fakeDoc.getElementById('appView');\n"
        + "const winListeners = new Map();\n"
        + "const win = { addEventListener: (t, fn) => winListeners.set(t, fn) };\n"
        + "bindGlobalUi(fakeDoc, win, { appView: () => appView, onDropFiles() {}, onEscape() {} });\n"
        + "const fire = (t, e = {}) => {\n"
        + "  e.preventDefault ||= () => {};\n"
        + "  for (const fn of fakeDoc.listeners[t] || []) fn(e);\n"
        + "};\n"
        + "fire('dragenter', { dataTransfer: { types: ['Files'] } });\n"
        + "fire('dragenter', { dataTransfer: { types: ['Files'] } });\n"
        + "fire('dragleave', { relatedTarget: null });\n"
        + "const hiddenAfterWinLeave = overlay.classList.contains('hidden');\n"
        + "fire('dragenter', { dataTransfer: { types: ['Files'] } });\n"
        + "winListeners.get('blur')?.();\n"
        + "const hiddenAfterBlur = overlay.classList.contains('hidden');\n"
        + "fire('dragenter', { dataTransfer: { types: ['Files'] } });\n"
        + "fire('keydown', { key: 'Escape' });\n"
        + "const hiddenAfterEsc = overlay.classList.contains('hidden');\n"
        + "let fetches = 0;\n"
        + "const cat = new SlashSkillCatalog({\n"
        + "  api: async () => { fetches++; return { ok: true, json: async () => ({ ok: true, skills: [{ name: 'review' }] }) }; },\n"
        + "  getRole: () => 'main',\n"
        + "});\n"
        + "await cat.ready();\n"
        + "const beforeMiss = fetches;\n"
        + "await cat.ensureSkill('typo');\n"
        + "const afterFirstMiss = fetches;\n"
        + "const cachedBefore = cat.cache.get('main');\n"
        + "const secondHit = await cat.ensureSkill('typo');\n"
        + "const afterSecondMiss = fetches;\n"
        + "const cachePreserved = cat.cache.get('main') === cachedBefore;\n"
        + "fakeDoc.body = fakeDoc.createElement('body'); const navRoot = fakeDoc.createElement('aside');\n"
        + "fakeDoc.body.classList.add('prompt-nav-closed');\n"
        + "fakeDoc.body.appendChild(navRoot);\n"
        + "const navBtn = fakeDoc.createElement('button');\n"
        + "fakeDoc.getElementById = ((orig) => (id) => id === 'promptNavBtn' ? navBtn : orig(id))(fakeDoc.getElementById.bind(fakeDoc));\n"
        + "new PromptNavigator(fakeDoc, fakeDoc.createElement('main'), navRoot, {});\n"
        + "const navExpanded = navBtn.getAttribute('aria-expanded');\n"
        + "process.stdout.write(JSON.stringify({\n"
        + "  imeOk, hiddenAfterWinLeave, hiddenAfterBlur, hiddenAfterEsc,\n"
        + "  afterFirstMiss: afterFirstMiss - beforeMiss,\n"
        + "  afterSecondMiss: afterSecondMiss - afterFirstMiss,\n"
        + "  secondHit, cachePreserved, navExpanded,\n"
        + "}));\n"
    )
    assert out["imeOk"] is True
    assert out["hiddenAfterWinLeave"] is True
    assert out["hiddenAfterBlur"] is True
    assert out["hiddenAfterEsc"] is True
    assert out["afterFirstMiss"] <= 1
    assert out["afterSecondMiss"] == 0
    assert out["secondHit"] is False
    assert out["cachePreserved"] is True
    assert out["navExpanded"] == "false"
