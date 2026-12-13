"""Node DOM contracts for CLI ToolCall cards and Dispatch cards."""

from __future__ import annotations

import json

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_tool_card_lazy_body_expand_and_user_open_preserved() -> None:
    out = _run_node(
        f"import {{ TurnSteps }} from '{_STATIC}steps.js';\n"
        "const copied = [];\n"
        "const writeText = async (t) => { copied.push(t); };\n"
        "Object.defineProperty(globalThis, 'navigator', {\n"
        "  configurable: true, value: { clipboard: { writeText } },\n"
        "});\n"
        "const s = new TurnSteps(fakeDoc);\n"
        "s.record({ step: 1, tools: [{\n"
        "  index: 0, call_id: 'c1', name: 'bash',\n"
        "  args_summary: '`pytest -q`',\n"
        '  args: \'{"command":"pytest -q"}\', output: \'58 passed\',\n'
        "  done: true, is_error: false, duration_ms: 2100,\n"
        "}] });\n"
        "s.toggle.onclick();\n"
        "const card = s.byNum.get(1).cards.get(0);\n"
        "const headerCollapsed = card.header.getAttribute('aria-expanded');\n"
        "const headerText = card.header.textContent;\n"
        "const preCountBefore = card.body.querySelectorAll('pre').length;\n"
        "card.header.onclick();\n"
        "const preCountAfter = card.body.querySelectorAll('pre').length;\n"
        "const bodyNode = card.body.children[0];\n"
        "const copyBtns = [];\n"
        "const walk = (el) => {\n"
        "  if (el.classList.contains('tool-copy-btn')) copyBtns.push(el);\n"
        "  el.children.forEach(walk);\n"
        "};\n"
        "walk(card.body);\n"
        "copyBtns[0].onclick();\n"
        "copyBtns[1].onclick();\n"
        "s.record({ step: 1, status: 'running' });\n"
        "s.settle('done');\n"
        "s.seal();\n"
        "const stillOpen = card.header.getAttribute('aria-expanded');\n"
        "const sameBodyKept = card.body.children[0] === bodyNode;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  headerCollapsed, headerText, preCountBefore, preCountAfter,\n"
        "  stillOpen, sameBodyKept, copied,\n"
        "}));"
    )
    assert out["headerCollapsed"] == "false"
    assert "✓" in out["headerText"]
    assert "bash pytest -q (2.1s)" in out["headerText"]
    assert out["preCountBefore"] == 0
    assert out["preCountAfter"] == 2
    assert out["stillOpen"] == "true"
    assert out["sameBodyKept"] is True
    assert out["copied"] == ['{"command":"pytest -q"}', "58 passed"]


def test_tool_card_edit_diff_and_failed_auto_expand() -> None:
    out = _run_node(
        f"import {{ TurnSteps }} from '{_STATIC}steps.js';\n"
        f"import {{ loadLanguage }} from '{_STATIC}highlight.js';\n"
        "await loadLanguage('diff');\n"
        "const s = new TurnSteps(fakeDoc);\n"
        "s.record({ step: 1, tools: [{\n"
        "  index: 0, call_id: 'e1', name: 'edit', args_summary: '`a.py`',\n"
        "  args: '{}', output: 'Edited a.py', done: true, is_error: false,\n"
        "  edit: { path: 'src/a.py', diff:\n"
        "'--- a/a.py\\n+++ b/a.py\\n-old\\n+new\\n', added_lines: 1,\n"
        "removed_lines: 1, stats_truncated: false },\n"
        "}] });\n"
        "s.toggle.onclick();\n"
        "const editCard = s.byNum.get(1).cards.get(0);\n"
        "const editHeader = editCard.header.textContent;\n"
        "editCard.header.onclick();\n"
        "const diffHtml = editCard.body.querySelector('code').innerHTML;\n"
        "const s2 = new TurnSteps(fakeDoc);\n"
        "s2.record({ step: 1, tools: [{\n"
        "  index: 0, call_id: 'f1', name: 'bash', args_summary: '`bad`',\n"
        "  args: '{}', output: 'Traceback\\nFATAL ERROR TAIL', done:\n"
        "true, is_error: true,\n"
        "}] });\n"
        "const errCard = s2.byNum.get(1).cards.get(0);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  editHeader, diffHtml,\n"
        "  listOpen: !s2.isCollapsed(),\n"
        "  errExpanded: errCard.header.getAttribute('aria-expanded'),\n"
        "  errText: errCard.body.textContent,\n"
        "}));"
    )
    assert "edit src/a.py (+1 -1)" in out["editHeader"]
    assert "hljs" in out["diffHtml"]
    assert out["listOpen"] is True
    assert out["errExpanded"] == "true"
    assert "FATAL ERROR TAIL" in out["errText"]


def test_tool_card_expand_all_and_collapse_all_toolbar() -> None:
    out = _run_node(
        f"import {{ TurnSteps }} from '{_STATIC}steps.js';\n"
        "const s = new TurnSteps(fakeDoc);\n"
        "s.record({ step: 1, tools: [\n"
        "  { index: 0, name: 'read', args_summary: '`a`', args: '{}',\n"
        " output: 'A', done: true, is_error: false },\n"
        "  { index: 1, name: 'read', args_summary: '`b`', args: '{}',\n"
        " output: 'B', done: true, is_error: false },\n"
        "] });\n"
        "s.expandAllBtn.onclick();\n"
        "const cards = [...s.byNum.get(1).cards.values()];\n"
        "const afterExpand = cards.map((c) =>\n"
        "c.header.getAttribute('aria-expanded'));\n"
        "const built = cards.map((c) => c.bodyBuilt);\n"
        "s.collapseAllBtn.onclick();\n"
        "const afterCollapse = cards.map((c) =>\n"
        "c.header.getAttribute('aria-expanded'));\n"
        "process.stdout.write(JSON.stringify({\n"
        "  expandLabel: s.expandAllBtn.textContent,\n"
        "  collapseLabel: s.collapseAllBtn.textContent,\n"
        "  afterExpand, built, afterCollapse,\n"
        "}));"
    )
    assert out["expandLabel"] == "展开全部"
    assert out["collapseLabel"] == "收起全部"
    assert out["afterExpand"] == ["true", "true"]
    assert out["built"] == [True, True]
    assert out["afterCollapse"] == ["false", "false"]


def test_dispatch_card_lazy_detail_fetch_once_switch_and_file_chips() -> None:
    full_goal = "Full untruncated dispatch goal. " * 150
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const apiCalls = [];\n"
        "const switches = [];\n"
        "const chips = [];\n"
        f"const fullGoal = {json.dumps(full_goal)};\n"
        "const api = async (url) => {\n"
        "  apiCalls.push(url);\n"
        "  return { ok: true, json: async () => ({\n"
        "    ok: true, status: 'done', report_status: 'done',\n"
        "    summary: 'receipt ok',\n"
        "    dispatch: { goal: fullGoal, files: ['src/a.py',\n"
        "'src/b.py'], constraints: 'none', acceptance: 'green',\n"
        "mode: 'sync', truncated: false },\n"
        "  }) };\n"
        "};\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  api, currentThread: () => 'web:room 1',\n"
        "  onSwitchSpecialist: (s) => switches.push(s),\n"
        "  onFileChip: (f, tid) => chips.push(f + '@' + tid),\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'task_started', task_id: 'd1', specialist: 'coder', seq: 1,\n"
        "  created_at: '2026-12-10T10:00:00Z',\n"
        "  payload: {\n"
        "    kind: 'dispatch', sender: 'agent', sender_specialist: 'main',\n"
        "    created_at: '2026-12-10T10:00:00Z', status: 'running',\n"
        "    prompt_truncated: true,\n"
        "    dispatch: { goal: fullGoal.slice(0, 800), files:\n"
        "['src/a.py'], constraints: 'c', acceptance: 'a', mode:\n"
        "'sync', truncated: true },\n"
        "  },\n"
        "});\n"
        "const card = feed.turns.get('d1').dispatchCard;\n"
        "const headerText = card.head.textContent;\n"
        "const toggle = card.goalToggle;\n"
        "const expandedBefore = toggle.getAttribute('aria-expanded');\n"
        "const p1 = card.toggleGoal();\n"
        "const p2 = card.toggleGoal();\n"
        "await Promise.all([p1, p2]);\n"
        "await card.toggleGoal();\n"
        "if (!card.goalExpanded) { await card.toggleGoal(); }\n"
        "const goalAfter = card.goalEl.textContent;\n"
        "const chipEls = card.filesEl.children;\n"
        "const chipTags = chipEls.map((c) => c.tagName);\n"
        "chipEls[1].onclick();\n"
        "card.switchBtn.onclick();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  apiCalls, headerText, expandedBefore, goalLen: goalAfter.length,\n"
        "  fullLen: fullGoal.length, goalMatches: goalAfter === fullGoal,\n"
        "  chipTags, chips, switches,\n"
        "}));"
    )
    assert len(out["apiCalls"]) == 1, out["apiCalls"]
    assert out["apiCalls"][0] == "/api/threads/web%3Aroom%201/tasks/d1"
    assert "main → coder" in out["headerText"]
    assert out["expandedBefore"] == "false"
    assert out["goalMatches"] is True
    assert out["chipTags"] == ["BUTTON", "BUTTON"]
    assert out["chips"] == ["src/b.py@d1"]
    assert out["switches"] == ["coder"]


def test_dispatch_and_toolcards_live_vs_history_parity() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const ts = '2026-12-10T10:00:00Z';\n"
        "const te = '2026-12-10T10:00:05Z';\n"
        "const dispatch = { goal: 'Fix bug', files: ['x.py'],\n"
        "constraints: 'safe', acceptance: 'ok', mode: 'sync',\n"
        "truncated: false };\n"
        "const tools = [{ index: 0, call_id: 'c1', name: 'bash',\n"
        "args_summary: '`ls`', args: '{}', output: 'ok', done: true,\n"
        "is_error: false, duration_ms: 100 }];\n"
        "const events = [\n"
        "  { seq: 1, kind: 'task_started', task_id: 'd1',\n"
        "specialist: 'coder', created_at: ts, payload: { kind:\n"
        "'dispatch', sender: 'agent', sender_specialist: 'main',\n"
        "created_at: ts, status: 'running', dispatch } },\n"
        "  { seq: 2, kind: 'step', task_id: 'd1', specialist:\n"
        "'coder', created_at: ts, payload: { step: 1, tools } },\n"
        "  { seq: 3, kind: 'agent_report', task_id: 'd1',\n"
        "specialist: 'coder', created_at: te, payload: { text:\n"
        "'done summary', report_status: 'done' } },\n"
        "];\n"
        "const live = makeFeedView(FeedView);\n"
        "for (const ev of events) { live.applyEvent(ev); }\n"
        "const lv = live.turns.get('d1');\n"
        "lv.steps.toggle.onclick();\n"
        "const hist = makeFeedView(FeedView);\n"
        "const turns = [{ task_id: 'd1', session_id: 's1', kind:\n"
        "'dispatch', sender: 'agent', sender_specialist: 'main',\n"
        "prompt: 'Fix bug', specialist: 'coder', created_at: ts,\n"
        "updated_at: te, status: 'done', report_status: 'done',\n"
        "summary_preview: 'done summary', dispatch }];\n"
        "const compactEvents = [\n"
        "  { seq: 2, kind: 'step', task_id: 'd1', specialist:\n"
        "'coder', created_at: ts, payload: { step: 1, tools } },\n"
        "  { seq: 3, kind: 'agent_report', task_id: 'd1',\n"
        "specialist: 'coder', created_at: te, payload: { text:\n"
        "'done summary', report_status: 'done' } },\n"
        "];\n"
        "hist.applyHistory(turns, compactEvents);\n"
        "const hv = hist.turns.get('d1');\n"
        "hv.steps.toggle.onclick();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  liveDispatch: lv.dispatchCard.root.innerHTML,\n"
        "  histDispatch: hv.dispatchCard.root.innerHTML,\n"
        "  liveSteps: lv.steps.list.innerHTML,\n"
        "  histSteps: hv.steps.list.innerHTML,\n"
        "  liveDur: lv.dispatchCard.durationEl.textContent,\n"
        "}));"
    )
    assert out["liveDispatch"] == out["histDispatch"]
    assert out["liveSteps"] == out["histSteps"]
    assert out["liveDur"] == "5.0s"


def test_toolcards_and_dispatch_xss_innerhtml_hook() -> None:
    payload = (
        '<img src=x onerror=alert(1)><script>alert(1)</script>'
        '<svg onload=alert(1)>javascript:alert(1)'
    )
    out = _run_node(
        "const htmlWrites = [];\n"
        "const desc =\n"
        "Object.getOwnPropertyDescriptor(FakeEl.prototype,\n"
        "'innerHTML');\n"
        "Object.defineProperty(FakeEl.prototype, 'innerHTML', {\n"
        "  get() { return desc.get.call(this); },\n"
        "  set(v) { htmlWrites.push(String(v)); desc.set.call(this, v); },\n"
        "});\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ loadLanguage }} from '{_STATIC}highlight.js';\n"
        "await loadLanguage('diff');\n"
        f"const evil = {json.dumps(payload)};\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyEvent({ kind: 'task_started', task_id: 'd1',\n"
        "specialist: 'coder', seq: 1, payload: {\n"
        "  kind: 'dispatch', sender: 'agent', sender_specialist:\n"
        "'main', status: 'running',\n"
        "  dispatch: { goal: evil, files: [evil], constraints: evil,\n"
        "acceptance: evil, mode: 'sync', truncated: false },\n"
        "} });\n"
        "feed.applyEvent({ kind: 'step', task_id: 'd1', specialist:\n"
        "'coder', seq: 2, payload: {\n"
        "  step: 1, tools: [\n"
        "    { index: 0, call_id: 'c1', name: 'bash', args_summary:\n"
        "evil, args: evil, output: evil, done: true, is_error: false\n"
        "},\n"
        "    { index: 1, call_id: 'c2', name: 'edit', args_summary:\n"
        "evil, args: '{}', output: 'Edited', done: true, is_error:\n"
        "false, edit: { path: evil, diff: '--- a/x\\n+++ b/x\\n+' +\n"
        "evil + '\\n', added_lines: 1, removed_lines: 0 } },\n"
        "  ],\n"
        "} });\n"
        "feed.applyEvent({ kind: 'agent_report', task_id: 'd1',\n"
        "specialist: 'coder', seq: 3, payload: { text: evil,\n"
        "report_status: 'done' } });\n"
        "const view = feed.turns.get('d1');\n"
        "view.steps.expandAllBtn.onclick();\n"
        "await view.dispatchCard.toggleGoal();\n"
        "const allHtml = htmlWrites.join('\\n') + '\\n' +\n"
        "view.root.innerHTML;\n"
        "const anchors = view.root.querySelectorAll('a').length;\n"
        "const realTags = allHtml.match(/<[a-zA-Z][^>]*>/g) || [];\n"
        "const badTag = realTags.some((t) =>\n"
        "/\\son\\w+\\s*=|javascript:/i.test(t));\n"
        "process.stdout.write(JSON.stringify({\n"
        "  hasImg: allHtml.includes('<img'),\n"
        "  hasScript: allHtml.includes('<script'),\n"
        "  hasSvg: allHtml.includes('<svg'),\n"
        "  badTag, hasJsHref: allHtml.includes('href=\"javascript:'),\n"
        " anchors,\n"
        "}));"
    )
    assert out["hasImg"] is False
    assert out["hasScript"] is False
    assert out["hasSvg"] is False
    assert out["badTag"] is False
    assert out["hasJsHref"] is False
    assert out["anchors"] == 0

def test_dispatch_detail_cache_export_clears() -> None:
    out = _run_node(
        f"import {{ DispatchCard, clearDispatchDetailCache }} from\n"
        f"'{_STATIC}dispatch_card.js';\n"
        "clearDispatchDetailCache();\n"
        "let calls = 0;\n"
        "const card = new DispatchCard(fakeDoc, {\n"
        "  threadKey: () => 'web:t',\n"
        "  api: async () => { calls++; return { ok: true, json:\n"
        "async () => ({ ok: true, dispatch: { goal: 'G'.repeat(1200),\n"
        " files: [], constraints: '', acceptance: '', truncated:\n"
        "false } }) }; },\n"
        "});\n"
        "card.update({ taskId: 'x1', specialist: 'eval', dispatch: {\n"
        "goal: 'short', files: [], constraints: '', acceptance: '',\n"
        "truncated: true } });\n"
        "await card.toggleGoal();\n"
        "card.goalExpanded = false;\n"
        "await card.toggleGoal();\n"
        "const len = card.goalEl.textContent.length;\n"
        "process.stdout.write(JSON.stringify({ calls, len }));"
    )
    assert out == {"calls": 1, "len": 1200}


def test_live_vs_compact_retry_step_title_parity() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const tools = [{ index: 0, call_id: 'c1', name: 'bash',\n"
        "  args_summary: '`ls`', args: '{}', output: 'ok',\n"
        "  done: true, is_error: false, duration_ms: 12 }];\n"
        "const live = makeFeedView(FeedView);\n"
        "const liveSeq = [\n"
        "  { seq: 1, kind: 'task_started', task_id: 't1',\n"
        "    specialist: 'main',\n"
        "    payload: { prompt: 'go', kind: 'ingress' } },\n"
        "  { seq: 2, kind: 'step', task_id: 't1', specialist: 'main',\n"
        "    payload: { step: 1, status: 'running' } },\n"
        "  { seq: 3, kind: 'step', task_id: 't1', specialist: 'main',\n"
        "    payload: { step: 1, tools } },\n"
        "  { seq: 4, kind: 'step', task_id: 't1', specialist: 'main',\n"
        "    payload: { step: 1, status: 'retry', attempt: 2 } },\n"
        "  { seq: 5, kind: 'final', task_id: 't1', specialist: 'main',\n"
        "    payload: { text: 'done' } },\n"
        "];\n"
        "for (const ev of liveSeq) { live.applyEvent(ev); }\n"
        "const lv = live.turns.get('t1');\n"
        "const hist = makeFeedView(FeedView);\n"
        "const retryMerged = { step: 1, status: 'retry', attempt: 2, tools };\n"
        "const compactEvents = [\n"
        "  { seq: 4, kind: 'step', task_id: 't1', specialist: 'main',\n"
        "    payload: retryMerged },\n"
        "  { seq: 5, kind: 'final', task_id: 't1', specialist: 'main',\n"
        "    payload: { text: 'done' } },\n"
        "];\n"
        "const turns = [{ task_id: 't1', session_id: 's1', kind: 'ingress',\n"
        "  prompt: 'go', specialist: 'main', status: 'done' }];\n"
        "hist.applyHistory(turns, compactEvents);\n"
        "const hv = hist.turns.get('t1');\n"
        "lv.steps.toggle.onclick();\n"
        "hv.steps.toggle.onclick();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  liveLabel: lv.steps.lastLabel, histLabel: hv.steps.lastLabel,\n"
        "  liveToggle: lv.steps.toggle.textContent,\n"
        "  histToggle: hv.steps.toggle.textContent,\n"
        "  liveHtml: lv.steps.list.innerHTML,\n"
        "  histHtml: hv.steps.list.innerHTML,\n"
        "  histHasCards: Boolean(hv.steps.byNum.get(1).cards?.size),\n"
        "}));"
    )
    assert out["liveLabel"] == "step 1 · 第 2 次重试"
    assert out["histLabel"] == out["liveLabel"]
    assert out["histToggle"] == out["liveToggle"]
    assert out["histHtml"] == out["liveHtml"]
    assert out["histHasCards"] is True


def test_dispatch_card_status_mapping_and_history_sender_parity() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "const mkStart = (id, spec, sender) => ({\n"
        "  kind: 'task_started', task_id: id, specialist: spec, seq: 1,\n"
        "  payload: { kind: 'dispatch', sender: 'agent',\n"
        "    sender_specialist: sender, status: 'running',\n"
        "    dispatch: { goal: 'g-' + id, files: [], mode: 'sync' } },\n"
        "});\n"
        "feed.applyEvent(mkStart('d_err', 'coder', 'main'));\n"
        "feed.applyEvent({ kind: 'error', task_id: 'd_err', specialist: 'coder',\n"
        "  seq: 2, payload: { text: 'boom' } });\n"
        "feed.applyEvent(mkStart('d_blk', 'eval', 'coder'));\n"
        "feed.applyEvent({ kind: 'agent_report', task_id: 'd_blk', specialist: 'eval',\n"
        "  seq: 3, payload: { text: 'blocked', report_status: 'blocked' } });\n"
        "feed.applyEvent(mkStart('d_nd', 'coder', 'main'));\n"
        "feed.applyEvent({ kind: 'agent_report', task_id: 'd_nd', specialist: 'coder',\n"
        "  seq: 4, payload: { text: 'need approval', report_status: 'need_decision' } });\n"
        "feed.applyEvent(mkStart('d_wait', 'eval', 'coder'));\n"
        "feed.applyEvent({ kind: 'need_decision', task_id: 'd_wait', specialist: 'eval',\n"
        "  seq: 5, payload: { approval_id: 'a1', text: 'ok?' } });\n"
        "const live = {\n"
        "  err: feed.turns.get('d_err').dispatchCard.statusEl.textContent,\n"
        "  blk: feed.turns.get('d_blk').dispatchCard.statusEl.textContent,\n"
        "  nd: feed.turns.get('d_nd').dispatchCard.statusEl.textContent,\n"
        "  wait: feed.turns.get('d_wait').dispatchCard.statusEl.textContent,\n"
        "};\n"
        "const feed2 = makeFeedView(FeedView);\n"
        "feed2.applyHistory(\n"
        "  [{ task_id: 'd_hist', specialist: 'eval', kind: 'dispatch',\n"
        "     sender: 'agent', sender_specialist: 'coder', status: 'done',\n"
        "     prompt: 'g', dispatch: { goal: 'g', files: [], mode: 'async' } }],\n"
        "  [{ task_id: 'd_hist', specialist: 'eval', kind: 'step', seq: 1,\n"
        "     payload: { step: 1, tools: [{ index: 0, name: 'bash', done: true,\n"
        "       is_error: true, output: 'old error' }] } }],\n"
        ");\n"
        "const histRoute = feed2.turns.get('d_hist').dispatchCard.routeEl.textContent;\n"
        "const histCollapsed = feed2.turns.get('d_hist').steps.isCollapsed();\n"
        "process.stdout.write(JSON.stringify({ live, histRoute, histCollapsed }));"
    )
    assert "失败" in out["live"]["err"]
    assert "受阻" in out["live"]["blk"]
    assert "待拍板" in out["live"]["nd"]
    assert "待拍板" in out["live"]["wait"]
    assert out["histRoute"].startswith("coder → eval")
    assert out["histCollapsed"] is True


def test_dispatch_detail_cache_lru_and_retry_and_truncated_diff_sections() -> None:
    out = _run_node(
        f"import {{ DispatchCard, clearDispatchDetailCache }} from '{_STATIC}dispatch_card.js';\n"
        f"import {{ TurnSteps }} from '{_STATIC}steps.js';\n"
        "clearDispatchDetailCache();\n"
        "for (let i = 0; i < 130; i++) {\n"
        "  const dc = new DispatchCard(fakeDoc, {\n"
        "    threadKey: () => 'web:t',\n"
        "    api: async () => ({ ok: true, json: async () => ({\n"
        "      ok: true, dispatch: { goal: 'g' + i, files: [], truncated: false },\n"
        "    }) }),\n"
        "  });\n"
        "  dc.update({ taskId: 'lru_' + i, specialist: 'coder',\n"
        "    dispatch: { goal: 'x', files: [], truncated: true } });\n"
        "  await dc.toggleGoal();\n"
        "}\n"
        "const s = new TurnSteps(fakeDoc);\n"
        "s.record({ step: 1, tools: [{\n"
        "  index: 0, name: 'edit', args: '{\"path\":\"big.py\"}',\n"
        "  output: 'Edited big.py', done: true, is_error: false,\n"
        "  edit: { path: 'big.py', diff: '@@ -1 +1 @@\\n-a\\n+b\\n',\n"
        "    diff_truncated: true, added_lines: 261, removed_lines: 260,\n"
        "    stats_truncated: false },\n"
        "}] });\n"
        "s.toggle.onclick();\n"
        "const card = s.byNum.get(1).cards.get(0);\n"
        "card.setOpen(true);\n"
        "const bodyText = card.body.textContent;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  hasDiff: bodyText.includes('+261 -260'),\n"
        "  hasArgs: bodyText.includes('Args') && bodyText.includes('big.py'),\n"
        "  hasOutput: bodyText.includes('Edited big.py'),\n"
        "}));"
    )
    assert out["hasDiff"] is True
    assert out["hasArgs"] is True
    assert out["hasOutput"] is True


def test_copy_text_exec_command_fallback_on_plain_http() -> None:
    out = _run_node(
        f"import {{ copyText }} from '{_STATIC}controls.js';\n"
        "const copied = [];\n"
        "Object.defineProperty(globalThis, 'navigator', {\n"
        "  configurable: true, value: {},\n"
        "});\n"
        "fakeDoc.body = new FakeEl('body');\n"
        "fakeDoc.execCommand = (cmd) => { copied.push(cmd); return true; };\n"
        "const btn = new FakeEl('button');\n"
        "btn.textContent = '复制';\n"
        "const ok = await copyText(fakeDoc, 'hello-http', btn);\n"
        "process.stdout.write(JSON.stringify({ ok, copied, label: btn.textContent }));"
    )
    assert out["ok"] is True
    assert out["copied"] == ["copy"]
    assert out["label"] == "已复制"
