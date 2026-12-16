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
        "const goalAfter = card.goalEl.innerHTML;\n"
        "const chipEls = card.filesEl.children;\n"
        "const chipTags = chipEls.map((c) => c.tagName);\n"
        "chipEls[1].onclick();\n"
        "card.switchBtn.onclick();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  apiCalls, headerText, expandedBefore, goalHtml: goalAfter,\n"
        "  chipTags, chips, switches,\n"
        "}));"
    )
    assert len(out["apiCalls"]) == 1, out["apiCalls"]
    assert out["apiCalls"][0] == "/api/threads/web%3Aroom%201/tasks/d1"
    assert "main → coder" in out["headerText"]
    assert out["expandedBefore"] == "false"
    assert full_goal.strip() in out["goalHtml"]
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
        "const goalHtml = card.goalEl.innerHTML;\n"
        "process.stdout.write(JSON.stringify({ calls, goalHtml }));"
    )
    assert out["calls"] == 1
    assert "G" * 1200 in out["goalHtml"]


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


def test_dispatch_card_collapses_terminal_to_one_line() -> None:
    out = _run_node(
        f"import {{ DispatchCard }} from '{_STATIC}dispatch_card.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const c = new DispatchCard(fakeDoc, {});\n"
        "c.update({ taskId: 'a', sender: 'main', specialist: 'coder',\n"
        "  status: 'running', mode: 'async',\n"
        "  goal: '实现 **折叠** 卡片' });\n"
        "const runningOpen = c.open && !c.body.classList.contains('hidden');\n"
        "c.update({ status: 'done', reportStatus: 'done',\n"
        "  summary: '## 结果\\n已支持 **Markdown** 与 `resolve_alias`。" +
        " 见[文档](https://example.com/a(1))\\n\\n- 第二点' });\n"
        "const doneCollapsed = {\n"
        "  open: c.open,\n"
        "  cls: c.root.classList.contains('is-collapsed'),\n"
        "  aria: c.headToggle.getAttribute('aria-expanded'),\n"
        "  chev: c.chevron.textContent,\n"
        "  bodyHidden: c.body.classList.contains('hidden'),\n"
        "  footHidden: c.foot.classList.contains('hidden'),\n"
        "  previewHidden: c.previewEl.classList.contains('hidden'),\n"
        "  preview: c.previewEl.textContent,\n"
        "};\n"
        "c.headToggle.onclick();\n"
        "const collapsedOnce = !c.open && c.foot.classList.contains('hidden');\n"
        "c.update({ summary: '更新后的回执' });\n"
        "const keptClosedAfterUpdate = !c.open;\n"
        "c.headToggle.onclick();\n"
        "const expandedAgain = c.open && !c.foot.classList.contains('hidden');\n"
        "c.update({ summary: '再次更新' });\n"
        "const keptOpenAfterUpdate = c.open;\n"
        "const noSummary = new DispatchCard(fakeDoc, {});\n"
        "noSummary.update({ status: 'running', goal: '无摘要目标' });\n"
        "noSummary.update({ status: 'done', reportStatus: 'done', summary: '' });\n"
        "const noSummaryOneLine = !noSummary.open && !noSummary.previewEl.classList.contains('hidden');\n"
        "const manual = new DispatchCard(fakeDoc, {});\n"
        "manual.update({ status: 'running', goal: 'g' });\n"
        "manual.headToggle.onclick();\n"
        "const userCollapsedRunning = !manual.open;\n"
        "manual.update({ status: 'done', reportStatus: 'done',\n"
        "  summary: 's' });\n"
        "const stayedCollapsedOnDone = !manual.open;\n"
        "const decide = new DispatchCard(fakeDoc, {});\n"
        "decide.update({ status: 'running', goal: 'g' });\n"
        "decide.update({ status: 'need_decision',\n"
        "  reportStatus: 'need_decision', summary: '是否继续？' });\n"
        "const decisionOpen = decide.open;\n"
        "const blk = new DispatchCard(fakeDoc, {});\n"
        "blk.update({ status: 'running', goal: 'g' });\n"
        "blk.update({ status: 'blocked',\n"
        "  reportStatus: 'blocked', summary: '缺少仓库访问权限' });\n"
        "const blockedOpen = blk.open && !blk.foot.classList.contains('hidden');\n"
        "const blkAria = blk.headToggle.getAttribute('aria-expanded');\n"
        "const blkManual = new DispatchCard(fakeDoc, {});\n"
        "blkManual.update({ status: 'running', goal: 'g' });\n"
        "blkManual.headToggle.onclick();\n"
        "blkManual.update({ status: 'blocked',\n"
        "  reportStatus: 'blocked', summary: '受阻原因' });\n"
        "const blockedKeptCollapsed = !blkManual.open;\n"
        "blkManual.update({ summary: '补充受阻细节' });\n"
        "const blockedStillCollapsed = !blkManual.open;\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyHistory(\n"
        "  [{ task_id: 'h1', kind: 'dispatch', specialist: 'main',\n"
        "     status: 'done', report_status: 'done', summary_preview: '历史回执',\n"
        "     dispatch: { goal: '历史目标', specialist: 'eval', files: [] } }],\n"
        "  [],\n"
        ");\n"
        "const histCard = feed.turns.get('h1').dispatchCard;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  runningOpen, doneCollapsed, collapsedOnce, expandedAgain,\n"
        "  keptOpenAfterUpdate, keptClosedAfterUpdate, noSummaryOneLine,\n"
        "  userCollapsedRunning,\n"
        "  stayedCollapsedOnDone, decisionOpen, blockedOpen, blkAria,\n"
        "  blockedKeptCollapsed, blockedStillCollapsed,\n"
        "  histOpen: histCard.open, histPreview: histCard.previewEl.textContent,\n"
        "}));"
    )
    assert out["runningOpen"] is True
    assert out["doneCollapsed"] == {
        "open": True,
        "cls": False,
        "aria": "true",
        "chev": "▾",
        "bodyHidden": True,
        "footHidden": False,
        "previewHidden": True,
        "preview": "结果 已支持 Markdown 与 resolve_alias。 见文档 第二点",
    }
    assert out["collapsedOnce"] is True
    assert out["expandedAgain"] is True
    assert out["keptOpenAfterUpdate"] is True
    assert out["keptClosedAfterUpdate"] is True
    assert out["noSummaryOneLine"] is True
    assert out["userCollapsedRunning"] is True
    assert out["stayedCollapsedOnDone"] is True
    assert out["decisionOpen"] is True
    assert out["blockedOpen"] is True
    assert out["blkAria"] == "true"
    assert out["blockedKeptCollapsed"] is True
    assert out["blockedStillCollapsed"] is True
    assert out["histOpen"] is True
    assert out["histPreview"] == "历史回执"


def test_dispatch_card_snippet_strips_table_and_list_markers() -> None:
    out = _run_node(
        f"import {{ DispatchCard }} from '{_STATIC}dispatch_card.js';\n"
        "const c = new DispatchCard(fakeDoc, {});\n"
        "c.update({ taskId: 'snip', specialist: 'eval', status: 'done',\n"
        "  reportStatus: 'done',\n"
        "  summary: '| 模块 | 结论 |\\n| :--- | ---: |\\n"
        "| `db.py` | **正常** |\\n\\n---\\n\\n"
        "- [x] 第一项\\n* 第二项\\n1. 第三项\\n  - 子项\\n> 备注' });\n"
        "const tableSnippet = c.previewEl.textContent;\n"
        "c.update({ summary: '--- | ---\\n| --- |\\n+ 唯一项' });\n"
        "const bareDelimSnippet = c.previewEl.textContent;\n"
        "c.dispose();\n"
        "process.stdout.write(JSON.stringify({ tableSnippet, bareDelimSnippet }));"
    )
    assert out["tableSnippet"] == (
        "模块 结论 db.py 正常 第一项 第二项 第三项 子项 备注"
    )
    assert out["bareDelimSnippet"] == "唯一项"


def test_dispatch_card_renders_markdown_in_all_text_sections() -> None:
    out = _run_node(
        f"import {{ DispatchCard }} from '{_STATIC}dispatch_card.js';\n"
        f"import {{ loadLanguage }} from '{_STATIC}highlight.js';\n"
        "const c = new DispatchCard(fakeDoc, {});\n"
        "c.update({\n"
        "  taskId: 'md1', specialist: 'coder', status: 'done',\n"
        "  reportStatus: 'done',\n"
        "  dispatch: {\n"
        "    goal: '修复 **派单卡片** 的 `Markdown`：\\n\\n- 第一项\\n- 第二项',\n"
        "    constraints: '1. 只改前端\\n2. 保持 **XSS** 安全',\n"
        "    acceptance: '- 单行折叠\\n- 渲染列表',\n"
        "    files: [],\n"
        "  },\n"
        "  summary: '### 完成摘要\\n\\n参考 [文档](https://example.com)\\n\\n"
        "```python\\ndef f():\\n    return 1\\n```',\n"
        "});\n"
        "const goalHtml = c.goalEl.innerHTML;\n"
        "const consHtml = c.consEl.innerHTML;\n"
        "const accHtml = c.accEl.innerHTML;\n"
        "const sumBefore = c.summaryEl.innerHTML;\n"
        "await loadLanguage('python');\n"
        "await Promise.resolve();\n"
        "const sumAfter = c.summaryEl.innerHTML;\n"
        "c.dispose();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  goalHtml, consHtml, accHtml, sumBefore, sumAfter,\n"
        "}));"
    )
    assert "<strong>派单卡片</strong>" in out["goalHtml"]
    assert "<code>Markdown</code>" in out["goalHtml"]
    assert "<ul>" in out["goalHtml"]
    assert "<li>第一项</li>" in out["goalHtml"]
    assert "<ol>" in out["consHtml"]
    assert "<strong>XSS</strong>" in out["consHtml"]
    assert "<ul>" in out["accHtml"]
    assert "<li>单行折叠</li>" in out["accHtml"]
    assert "<h3" in out["sumBefore"]
    assert 'href="https://example.com"' in out["sumBefore"]
    assert 'rel="noopener noreferrer"' in out["sumBefore"]
    assert "hljs-keyword" not in out["sumBefore"]
    assert '<span class="hljs-keyword">def</span>' in out["sumAfter"]


def test_dispatch_card_markdown_xss_sanitized_in_all_sections() -> None:
    payload = (
        "<script>alert(1)</script><img src=x onerror=alert(1)>"
        "<svg onload=alert(1)>\n\n"
        "[bad](javascript:alert(1)) [ok](https://ok.example)"
    )
    out = _run_node(
        f"import {{ DispatchCard }} from '{_STATIC}dispatch_card.js';\n"
        "const proto = FakeEl.prototype;\n"
        "const orig = Object.getOwnPropertyDescriptor(proto, 'innerHTML');\n"
        "const writes = [];\n"
        "Object.defineProperty(proto, 'innerHTML', {\n"
        "  configurable: true,\n"
        "  get() { return orig.get.call(this); },\n"
        "  set(v) { writes.push(String(v)); orig.set.call(this, v); },\n"
        "});\n"
        f"const evil = {json.dumps(payload)};\n"
        "const c = new DispatchCard(fakeDoc, {});\n"
        "c.update({ taskId: 'xss', specialist: 'eval', status: 'done',\n"
        "  reportStatus: 'done', summary: evil,\n"
        "  dispatch: { goal: evil, constraints: evil, acceptance: evil,\n"
        "    files: [] } });\n"
        "c.setOpen(true);\n"
        "const html = writes.join('\\n') + '\\n' + c.root.innerHTML;\n"
        "const realTags = html.match(/<[a-zA-Z][^>]*>/g) || [];\n"
        "const badRe = /\\son\\w+\\s*=|javascript:/i;\n"
        "const badTag = realTags.some((t) => badRe.test(t));\n"
        "c.dispose();\n"
        "process.stdout.write(JSON.stringify({ html, badTag }));"
    )
    html = out["html"]
    assert "<script" not in html
    assert "<img" not in html
    assert "<svg" not in html
    assert out["badTag"] is False
    assert 'href="https://ok.example"' in html


def test_dispatch_card_dispose_unsubscribes_markdown_streams() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ loadLanguage }} from '{_STATIC}highlight.js';\n"
        "let rendersAfterReset = 0;\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyEvent({\n"
        "  kind: 'task_started', task_id: 'd-rust', seq: 1,\n"
        "  specialist: 'coder',\n"
        "  payload: { kind: 'dispatch', sender_specialist: 'main',\n"
        "    status: 'running',\n"
        "    dispatch: { goal: 'g', specialist: 'coder', files: [] } },\n"
        "});\n"
        "const view = feed.turns.get('d-rust');\n"
        "view.dispatchCard.update({\n"
        "  taskId: 'd-rust', specialist: 'coder', status: 'done',\n"
        "  reportStatus: 'done', summary: '```rust\\nfn main() {}\\n```',\n"
        "});\n"
        "const stream = view.dispatchCard._mdViews.summary;\n"
        "const origRefresh = stream.refresh.bind(stream);\n"
        "stream.refresh = () => { rendersAfterReset++; origRefresh(); };\n"
        "feed.reset();\n"
        "await loadLanguage('rust');\n"
        "await Promise.resolve();\n"
        "process.stdout.write(JSON.stringify({ rendersAfterReset }));"
    )
    assert out["rendersAfterReset"] == 0


def test_dispatch_card_dispose_ignores_inflight_goal_detail_fetch() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ clearDispatchDetailCache }} from "
        f"'{_STATIC}dispatch_card.js';\n"
        f"import {{ loadLanguage }} from '{_STATIC}highlight.js';\n"
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        "clearDispatchDetailCache();\n"
        "let finishAfterDispose = 0;\n"
        "let updateAfterDispose = 0;\n"
        "const origFinish = MarkdownStreamView.prototype.finish;\n"
        "const origUpdate = MarkdownStreamView.prototype.update;\n"
        "let disposed = false;\n"
        "MarkdownStreamView.prototype.finish = function (...a) {\n"
        "  if (disposed) finishAfterDispose++;\n"
        "  return origFinish.apply(this, a);\n"
        "};\n"
        "MarkdownStreamView.prototype.update = function (...a) {\n"
        "  if (disposed) updateAfterDispose++;\n"
        "  return origUpdate.apply(this, a);\n"
        "};\n"
        "let resolveApi;\n"
        "const api = () => new Promise((r) => { resolveApi = r; });\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  api, currentThread: () => 'web:t',\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'task_started', task_id: 'd-inflight', seq: 1,\n"
        "  specialist: 'coder',\n"
        "  payload: { kind: 'dispatch', sender_specialist: 'main',\n"
        "    status: 'running', prompt_truncated: true,\n"
        "    dispatch: { goal: 'trunc', constraints: 'c', acceptance: 'a',\n"
        "      specialist: 'coder', files: [], truncated: true } },\n"
        "});\n"
        "const dc = feed.turns.get('d-inflight').dispatchCard;\n"
        "dc.update({ summary: 'old receipt' });\n"
        "const pending = dc.toggleGoal();\n"
        "await Promise.resolve();\n"
        "feed.reset();\n"
        "disposed = true;\n"
        "resolveApi({ ok: true, json: async () => ({\n"
        "  ok: true, status: 'done', report_status: 'done',\n"
        "  summary: '```rust\\nfn main() {}\\n```',\n"
        "  dispatch: { goal: 'full goal', constraints: 'c2', acceptance: 'a2',\n"
        "    files: [], truncated: false },\n"
        "}) });\n"
        "await pending;\n"
        "await dc.toggleGoal();\n"
        "dc.update({ summary: 'late' });\n"
        "dc.setOpen(true);\n"
        "await loadLanguage('rust');\n"
        "await Promise.resolve();\n"
        "const liveViews = Object.values(dc._mdViews).filter(Boolean).length;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  finishAfterDispose, updateAfterDispose, liveViews,\n"
        "  goalExpanded: dc.goalExpanded, goalHtml: dc.goalEl.innerHTML,\n"
        "}));"
    )
    assert out["finishAfterDispose"] == 0
    assert out["updateAfterDispose"] == 0
    assert out["liveViews"] == 0
    assert out["goalExpanded"] is False
    assert out["goalHtml"] == "<p>trunc</p>\n"


def test_queue_delete_and_steer_dispose_dispatch_card_streams() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ loadLanguage }} from '{_STATIC}highlight.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "const cards = [];\n"
        "for (const [i, id] of ['q-del', 'q-steer'].entries()) {\n"
        "  feed.applyEvent({\n"
        "    kind: 'task_started', task_id: id, seq: i + 1,\n"
        "    specialist: 'coder',\n"
        "    payload: { kind: 'dispatch', sender_specialist: 'main',\n"
        "      status: 'queued',\n"
        "      dispatch: { goal: 'g', constraints: 'c', acceptance: 'a',\n"
        "        specialist: 'coder', files: [] } },\n"
        "  });\n"
        "  const dc = feed.turns.get(id).dispatchCard;\n"
        "  dc.update({ summary: '```rust\\nfn main() {}\\n```' });\n"
        "  const stream = dc._mdViews.summary;\n"
        "  const origUpdate = stream.update.bind(stream);\n"
        "  dc._updatesAfterRemove = 0;\n"
        "  stream.update = (...a) => { dc._updatesAfterRemove++;"
        " return origUpdate(...a); };\n"
        "  cards.push(dc);\n"
        "}\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: '', seq: 3,\n"
        "  payload: { state: 'queue_updated', op: 'deleted',"
        " task_id: 'q-del' } });\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: '', seq: 4,\n"
        "  payload: { state: 'queue_updated', op: 'steered',"
        " task_id: 'q-steer' } });\n"
        "await loadLanguage('rust');\n"
        "await Promise.resolve();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  remaining: [...feed.turns.keys()],\n"
        "  disposed: cards.map((c) => c.disposed),\n"
        "  liveViews: cards.map((c) =>\n"
        "    Object.values(c._mdViews).filter(Boolean).length),\n"
        "  updates: cards.map((c) => c._updatesAfterRemove),\n"
        "}));"
    )
    assert out["remaining"] == []
    assert out["disposed"] == [True, True]
    assert out["liveViews"] == [0, 0]
    assert out["updates"] == [0, 0]
