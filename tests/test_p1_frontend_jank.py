"""P1 Slice 2 frontend frame, sidebar, markdown, CV, and blocked FSM tests."""

from __future__ import annotations

import json
from typing import Any, cast

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_p01_pending_deltas_flush_synchronously_on_final_and_decision() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "let rafSeq = 1; const rafMap = new Map();\n"
        "globalThis.requestAnimationFrame = (fn) => { const id = rafSeq++; rafMap.set(id, fn); return id; };\n"
        "globalThis.cancelAnimationFrame = (id) => { rafMap.delete(id); };\n"
        "const rafQ = { get length() { return rafMap.size; }, shift() { const e = rafMap.entries().next().value; if (e) { rafMap.delete(e[0]); return e[1]; } return () => {}; } };\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyEvent({ kind: 'task_started', task_id: 't1', seq: 1, payload: { status: 'running', prompt: 'q' } });\n"
        "feed.applyEvent({ kind: 'text_delta', task_id: 't1', seq: 2, payload: { step: 1, delta: 'A' } });\n"
        "feed.applyEvent({ kind: 'text_delta', task_id: 't1', seq: 3, payload: { step: 1, delta: 'B' } });\n"
        "const queuedBeforeFinal = rafMap.has(feed.frames.raf) ? 1 : 0;\n"
        "feed.applyEvent({ kind: 'final', task_id: 't1', seq: 4, payload: { text: 'AB' } });\n"
        "const afterFinal = feed.turns.get('t1').composeText();\n"
        "const pendingAfterFinal = feed.frames.pending.size;\n"
        "feed.applyEvent({ kind: 'task_started', task_id: 't2', seq: 5, payload: { status: 'running', prompt: 'q2' } });\n"
        "feed.applyEvent({ kind: 'text_delta', task_id: 't2', seq: 6, payload: { step: 1, delta: 'pre' } });\n"
        "feed.applyEvent({ kind: 'need_decision', task_id: 't2', seq: 7, payload: { text: 'approve?' } });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  queuedBeforeFinal, afterFinal, pendingAfterFinal,\n"
        "  pendingAfterDecision: feed.frames.pending.size,\n"
        "  t2Text: feed.turns.get('t2').composeText(),\n"
        "}));"
    )
    assert out["queuedBeforeFinal"] == 1
    assert out["afterFinal"] == "AB"
    assert out["pendingAfterFinal"] == 0
    assert out["pendingAfterDecision"] == 0
    assert out["t2Text"]


def test_p02_projected_delta_does_not_steal_scroll_and_main_follows() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "let rafSeq = 1; const rafMap = new Map();\n"
        "globalThis.requestAnimationFrame = (fn) => { const id = rafSeq++; rafMap.set(id, fn); return id; };\n"
        "globalThis.cancelAnimationFrame = (id) => { rafMap.delete(id); };\n"
        "const rafQ = { shift() { const id = feed.frames.raf; const fn = rafMap.get(id); rafMap.delete(id); return fn || (() => {}); } };\n"
        "const feed = makeFeedView(FeedView);\n"
        "let follows = 0;\n"
        "const origFollow = feed.scroller.follow.bind(feed.scroller);\n"
        "feed.scroller.follow = () => { follows++; origFollow(); };\n"
        "feedElSetup: {\n"
        "  const peer = feed.ensureTurn('d1', 'coder', 's_peer');\n"
        "  peer.root.classList.add('is-dispatch-projection');\n"
        "  feed.applyEvent({ kind: 'text_delta', task_id: 'd1', specialist: 'coder', session_id: 's_peer', seq: 1, payload: { delta: 'bg' } });\n"
        "  rafQ.shift()();\n"
        "}\n"
        "const bgFollows = follows;\n"
        "feed.applyEvent({ kind: 'text_delta', task_id: 'd1', specialist: 'coder', session_id: 's_peer', seq: 2, payload: { delta: 'bg2' } });\n"
        "feed.applyEvent({ kind: 'text_delta', task_id: 'm1', specialist: 'main', session_id: 's_main', seq: 3, payload: { delta: 'fg' } });\n"
        "rafQ.shift()();\n"
        "process.stdout.write(JSON.stringify({ bgFollows, mixedFollows: follows }));"
    )
    assert out["bgFollows"] == 0
    assert out["mixedFollows"] == 1


def test_p03_frame_phase_order_measure_before_mutate_before_follow() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "let rafSeq = 1; const rafMap = new Map();\n"
        "globalThis.requestAnimationFrame = (fn) => { const id = rafSeq++; rafMap.set(id, fn); return id; };\n"
        "globalThis.cancelAnimationFrame = (id) => { rafMap.delete(id); };\n"
        "const rafQ = { shift() { const id = feed.frames.raf; const fn = rafMap.get(id); rafMap.delete(id); return fn || (() => {}); } };\n"
        "const feed = makeFeedView(FeedView);\n"
        "const phases = [];\n"
        "feed.feedEl.isConnected = true;\n"
        "feed.feedEl.getBoundingClientRect = () => { phases.push('read:feedRect'); return { top: 0, bottom: 600 }; };\n"
        "feed.doc.getSelection = () => { phases.push('read:selection'); return null; };\n"
        "const longText = '字'.repeat(1600);\n"
        "feed.applyEvent({ kind: 'text_delta', task_id: 't1', specialist: 'main', session_id: 's1', seq: 1, payload: { delta: longText } });\n"
        "const view = feed.turns.get('t1');\n"
        "view.root.isConnected = true;\n"
        "view.root.getBoundingClientRect = () => { phases.push('read:turnRect'); return { top: 50, bottom: 400 }; };\n"
        "const origFlush = view.flushStreaming.bind(view);\n"
        "view.flushStreaming = (...a) => { phases.push('mutate:turn'); return origFlush(...a); };\n"
        "const origSync = feed.syncRunning.bind(feed);\n"
        "feed.syncRunning = (...a) => { phases.push('mutate:syncRunning'); return origSync(...a); };\n"
        "const origFollow = feed.scroller.follow.bind(feed.scroller);\n"
        "feed.scroller.follow = () => { phases.push('follow'); origFollow(); };\n"
        "rafQ.shift()();\n"
        "const longPhases = [...phases];\n"
        "// Short reply frame must not read feed rect.\n"
        "phases.length = 0;\n"
        "feed.applyEvent({ kind: 'text_delta', task_id: 't2', specialist: 'main', session_id: 's1', seq: 2, payload: { delta: 'short' } });\n"
        "rafQ.shift()();\n"
        "const shortFeedReads = phases.filter((p) => p === 'read:feedRect').length;\n"
        "process.stdout.write(JSON.stringify({ phases: longPhases, shortPhases: phases, shortFeedReads }));"
    )
    phases = out["phases"]
    reads = [i for i, p in enumerate(phases) if p.startswith("read:")]
    mutates = [i for i, p in enumerate(phases) if p.startswith("mutate:")]
    assert reads and mutates
    assert max(reads) < min(mutates)
    assert phases[-1] == "follow"
    assert phases.count("read:selection") == 1
    assert phases.count("read:feedRect") == 1
    assert out["shortFeedReads"] == 0


def test_p04_offscreen_placeholder_not_measured_and_long_toggle_diff() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.feedEl.isConnected = true;\n"
        "feed.feedEl.getBoundingClientRect = () => ({ top: 0, bottom: 600 });\n"
        "const longText = '长'.repeat(1800);\n"
        "feed.applyEvent({ kind: 'text_delta', task_id: 't1', specialist: 'main', session_id: 's1', seq: 1, payload: { delta: longText } });\n"
        "feed.applyEvent({ kind: 'final', task_id: 't1', seq: 2, payload: { text: longText } });\n"
        "const view = feed.turns.get('t1');\n"
        "view.root.isConnected = true;\n"
        "let skipped = true;\n"
        "view.root.checkVisibility = () => !skipped;\n"
        "view.root.getBoundingClientRect = () => ({ top: 1200, bottom: 1420 });\n"
        "view.longMeasured = false;\n"
        "view.syncLongReply(longText, false);\n"
        "const offMeasured = view.longMeasured;\n"
        "const offCollapsed = view.body.classList.contains('is-collapsed');\n"
        "const btn = view.slot.querySelector('.long-reply-toggle');\n"
        "let labelWrites = 0;\n"
        "const desc = Object.getOwnPropertyDescriptor(FakeEl.prototype, 'textContent');\n"
        "Object.defineProperty(btn, 'textContent', {\n"
        "  get() { return desc.get.call(this); },\n"
        "  set(v) { labelWrites++; desc.set.call(this, v); },\n"
        "});\n"
        "view.syncLongReply(longText, false);\n"
        "const unchangedWrites = labelWrites;\n"
        "// Scroll into viewport: contentvisibilityautostatechange(!skipped).\n"
        "skipped = false;\n"
        "view.root.getBoundingClientRect = () => ({ top: 100, bottom: 400 });\n"
        "feed.feedEl.listeners['contentvisibilityautostatechange']({\n"
        "  skipped: false, target: view.root,\n"
        "});\n"
        "process.stdout.write(JSON.stringify({\n"
        "  offMeasured, offCollapsed, unchangedWrites,\n"
        "  inMeasured: view.longMeasured,\n"
        "  stillCollapsed: view.body.classList.contains('is-collapsed'),\n"
        "}));"
    )
    assert out["offMeasured"] is False
    assert out["offCollapsed"] is True
    assert out["unchangedWrites"] == 0
    assert out["inMeasured"] is True
    assert out["stillCollapsed"] is True


def test_p06_sidebar_formatter_memo_and_midnight_bucket() -> None:
    out = _run_node(
        f"import {{ formatTime, formatDayLabel }} from '{_STATIC}store.js';\n"
        f"import {{ ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const RealDate = Date;\n"
        "let fakeNow = new RealDate(2026, 5, 12, 23, 58, 0).getTime();\n"
        "globalThis.Date = class extends RealDate {\n"
        "  constructor(...a) { super(...(a.length ? a : [fakeNow])); }\n"
        "  static now() { return fakeNow; }\n"
        "};\n"
        "let intlBuilt = 0;\n"
        "const OrigIntlFmt = Intl.DateTimeFormat;\n"
        "Intl.DateTimeFormat = function (...a) { intlBuilt++; return new OrigIntlFmt(...a); };\n"
        "let localeCalls = 0;\n"
        "RealDate.prototype.toLocaleTimeString = () => { localeCalls++; return 'XX'; };\n"
        "const sameDay = new RealDate(2026, 5, 12, 9, 5, 0).toISOString();\n"
        "for (let i = 0; i < 502; i++) { formatTime(sameDay); }\n"
        "const beforeMidnight = formatTime(sameDay);\n"
        "fakeNow = new RealDate(2026, 5, 13, 0, 2, 0).getTime();\n"
        "const afterMidnight = formatTime(sameDay);\n"
        "let mmCalls = 0;\n"
        "globalThis.matchMedia = () => { mmCalls++; return { matches: true }; };\n"
        "const model = new ThreadListModel();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  intlBuilt, localeCalls, beforeMidnight, afterMidnight, mmCalls,\n"
        "  dayLabel: formatDayLabel(sameDay),\n"
        "}));"
    )
    assert out["intlBuilt"] == 1
    assert out["localeCalls"] == 0
    assert out["beforeMidnight"] == "09:05"
    assert out["afterMidnight"] == "6/12"
    assert out["dayLabel"] == "2026/6/12"


def test_p07_markdown_single_selection_snapshot_per_frame() -> None:
    out = _run_node(
        f"import {{ createMarkdownRenderer }} from '{_STATIC}markdown.js';\n"
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        "let selCalls = 0;\n"
        "const doc = {\n"
        "  ...fakeDoc,\n"
        "  getSelection: () => {\n"
        "    selCalls++;\n"
        "    return { isCollapsed: true, rangeCount: 0, anchorNode: null, focusNode: null };\n"
        "  },\n"
        "};\n"
        "const render = createMarkdownRenderer();\n"
        "const mv = new MarkdownStreamView(doc, new FakeEl('div'), { render });\n"
        "const text = Array.from({ length: 24 }, (_, i) => `Block ${i} **b**`).join('\\n\\n');\n"
        "mv.update(text, true);\n"
        "const updateCalls = selCalls;\n"
        "selCalls = 0;\n"
        "mv.finish(text);\n"
        "process.stdout.write(JSON.stringify({ updateCalls, finishCalls: selCalls }));"
    )
    assert out["updateCalls"] == 1
    assert out["finishCalls"] == 1


def test_p09_p10_reference_links_first_wins_debounce_and_fences() -> None:
    out = _run_node(
        f"import {{ createMarkdownRenderer, renderMarkdown }} from '{_STATIC}markdown.js';\n"
        "let fullPrefixRelexes = 0;\n"
        "const render = createMarkdownRenderer();\n"
        "const stream = render.createStream();\n"
        "const origLex = stream.cache.lex.bind(stream.cache);\n"
        "stream.cache.lex = (src, links) => {\n"
        "  if (src && src.length > 80 && src === stream.settledRaw) fullPrefixRelexes++;\n"
        "  return origLex(src, links);\n"
        "};\n"
        "const prefix = 'See [a][R] and [lit] and `[r]` and \\\\[r\\\\].\\n\\n' +\n"
        "  Array.from({ length: 10 }, (_, i) => `Paragraph ${i} **bold**.`).join('\\n\\n') + '\\n\\n';\n"
        "const full = prefix + '[r]: https://first.example/\\n\\nMore [b][r2].\\n\\n[R]: https://second.example/\\n\\n[r2]: <https://two.example> \"T\"\\n';\n"
        "for (let i = 1; i <= full.length; i++) {\n"
        "  stream.update(full.slice(0, i), (t) => t, true);\n"
        "}\n"
        "const html = stream.update(full, (t) => t, false).map((b) => b.html).join('');\n"
        "const direct = renderMarkdown.blocks(full).map((b) => b.html).join('');\n"
        "const fenced = 'Prose [fake] here.\\n\\n```md\\n[fake]: /not-a-link\\n```\\n';\n"
        "const fstream = render.createStream();\n"
        "const fhtml = fstream.update(fenced, (t) => t, false).map((b) => b.html).join('');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  fullPrefixRelexes,\n"
        "  first: html.includes('href=\"https://first.example/\"'),\n"
        "  secondIgnored: !html.includes('second.example'),\n"
        "  two: html.includes('href=\"https://two.example\"'),\n"
        "  litPlain: !html.includes('>[lit]</a>'),\n"
        "  codePlain: !html.includes('>[r]</a>') || html.split('<a').length === 3,\n"
        "  exactMatch: html === direct,\n"
        "  fencedSafe: !fhtml.includes('href=\"/not-a-link\"'),\n"
        "}));"
    )
    assert out["fullPrefixRelexes"] == 0
    assert out["first"] is True
    assert out["secondIgnored"] is True
    assert out["two"] is True
    assert out["litPlain"] is True
    assert out["exactMatch"] is True
    assert out["fencedSafe"] is True


def test_p16_content_visibility_gate_and_live_exemptions() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "for (let i = 0; i < 19; i++) {\n"
        "  feed.applyEvent({ kind: 'final', task_id: 't' + i, seq: i + 1, payload: { text: 'ok' } });\n"
        "}\n"
        "feed.syncRunning();\n"
        "const cv19 = feed.inner.dataset.cv || '0';\n"
        "feed.applyEvent({ kind: 'final', task_id: 't19', seq: 20, payload: { text: 'ok' } });\n"
        "feed.applyEvent({ kind: 'text_delta', task_id: 'live1', seq: 21, payload: { delta: 'streaming' } });\n"
        "feed.applyEvent({ kind: 'need_decision', task_id: 'ap1', seq: 22, payload: { text: 'ok?' } });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  cv19, cv22: feed.inner.dataset.cv,\n"
        "  settledLive: feed.turns.get('t1').root.classList.contains('is-live'),\n"
        "  streamLive: feed.turns.get('live1').root.classList.contains('is-live'),\n"
        "  streamAttr: feed.turns.get('live1').root.dataset.streaming,\n"
        "  approvalLive: feed.turns.get('ap1').root.classList.contains('is-live'),\n"
        "}));"
    )
    assert out["cv19"] == "0"
    assert out["cv22"] == "1"
    assert out["settledLive"] is False
    assert out["streamLive"] is True
    assert out["streamAttr"] == "true"
    assert out["approvalLive"] is True


def test_p17_p18_blocked_settled_agent_report_and_resume_fsm() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyHistory([\n"
        "  { task_id: 'b1', kind: 'ingress', status: 'blocked', prompt: 'b' },\n"
        "  { task_id: 'nd1', kind: 'ingress', status: 'need_decision', prompt: 'n' },\n"
        "  { task_id: 'r1', kind: 'ingress', status: 'running', prompt: 'r' },\n"
        "], []);\n"
        "const hist = {\n"
        "  bActive: feed.activeTasks.has('b1'),\n"
        "  bWaiting: feed.waitingTasks.has('b1'),\n"
        "  bBlocked: feed.turns.get('b1').isBlocked,\n"
        "  ndWaiting: feed.waitingTasks.has('nd1'),\n"
        "  ndPhase: feed.taskProgress.get('nd1')?.phase,\n"
        "  rActive: feed.activeTasks.has('r1'),\n"
        "};\n"
        "feed.applyEvent({ kind: 'final', task_id: 'r1', seq: 10, payload: { text: 'done' } });\n"
        "// agent_report with report_status=blocked must remove from activeTasks.\n"
        "feed.applyEvent({ kind: 'task_started', task_id: 'd1', seq: 11, payload: { status: 'running', kind: 'dispatch' } });\n"
        "const beforeReport = feed.activeTasks.has('d1');\n"
        "feed.applyEvent({ kind: 'agent_report', task_id: 'd1', seq: 12, payload: { text: 'stuck', report_status: 'blocked' } });\n"
        "const afterReport = feed.activeTasks.has('d1');\n"
        "// Same-task-id resume via task_started(running) and state_sync(resumed).\n"
        "feed.applyEvent({ kind: 'task_started', task_id: 'b1', seq: 13, payload: { status: 'running' } });\n"
        "const startReopen = !feed.turns.get('b1').terminal && feed.activeTasks.has('b1');\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'b1', seq: 14, payload: { state: 'blocked' } });\n"
        "const syncBlocked = !feed.activeTasks.has('b1') && feed.turns.get('b1').isBlocked;\n"
        "feed.applyEvent({ kind: 'state_sync', task_id: 'b1', seq: 15, payload: { state: 'resumed' } });\n"
        "const resumedReopen = !feed.turns.get('b1').terminal && feed.activeTasks.has('b1') && !feed.turns.get('b1').isBlocked;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  hist, beforeReport, afterReport, startReopen, syncBlocked, resumedReopen,\n"
        "}));"
    )
    assert out["hist"] == {
        "bActive": False,
        "bWaiting": False,
        "bBlocked": True,
        "ndWaiting": True,
        "ndPhase": "approval",
        "rActive": True,
    }
    assert out["beforeReport"] is True
    assert out["afterReport"] is False
    assert out["startReopen"] is True
    assert out["syncBlocked"] is True
    assert out["resumedReopen"] is True


def test_prepend_settle_fixes_cv_drift_without_yanking_find_jump() -> None:
    out = _run_node(
        f"import {{ SmartScrollController }} from '{_STATIC}smart_scroll.js';\n"
        "let rafSeq = 1; const rafMap = new Map();\n"
        "globalThis.requestAnimationFrame = (fn) => { const id = rafSeq++; rafMap.set(id, fn); return id; };\n"
        "globalThis.cancelAnimationFrame = (id) => { rafMap.delete(id); };\n"
        "const runNextFrame = () => { const batch = [...rafMap.values()]; rafMap.clear(); batch.forEach((fn) => fn()); };\n"
        "const parent = new FakeEl();\n"
        "const feed = parent.appendChild(new FakeEl('main'));\n"
        "feed.isConnected = true;\n"
        "feed.scrollHeight = 2000; feed.clientHeight = 400;\n"
        "feed.getBoundingClientRect = () => ({ top: 0, bottom: 400 });\n"
        "const inner = feed.appendChild(new FakeEl('div'));\n"
        "inner.className = 'feed-inner';\n"
        "const turn = inner.appendChild(new FakeEl('section'));\n"
        "turn.className = 'turn'; turn.isConnected = true;\n"
        "let turnTop = 120;\n"
        "turn.getBoundingClientRect = () => ({ top: turnTop - feed.scrollTop, bottom: turnTop - feed.scrollTop + 200 });\n"
        "feed.querySelector = (s) => (s === '.feed-inner' ? inner : null);\n"
        "inner.querySelectorAll = (s) => (s === '.turn' ? [turn] : []);\n"
        "turn.querySelectorAll = () => [];\n"
        "const sc = new SmartScrollController(fakeDoc, feed);\n"
        "sc.pinned = false;\n"
        "feed.scrollTop = 100; sc.lastTop = 100;\n"
        "const snap = sc.captureAnchor();\n"
        "const expectedTop = snap.top;\n"
        "// Simulate prepend of placeholder turns then materialization shift.\n"
        "turnTop += 1320;\n"
        "sc.restoreAnchor(snap);\n"
        "turnTop += 250; // CV materialization + native anchor residual\n"
        "runNextFrame(); runNextFrame();\n"
        "const settledTop = turn.getBoundingClientRect().top;\n"
        "// Inline expand via preserveAnchor must NOT schedule a settle that\n"
        "// later yanks the viewport back after FindBar jumps elsewhere.\n"
        "sc.preserveAnchor(() => { turnTop += 80; });\n"
        "sc.cancelAnchorSettle();\n"
        "feed.scrollTop = 1600; sc.lastTop = 1600;\n"
        "runNextFrame(); runNextFrame();\n"
        "const afterJumpTop = feed.scrollTop;\n"
        "// reset() must cancel any pending settle handle.\n"
        "sc.restoreAnchor(sc.captureAnchor());\n"
        "sc.reset();\n"
        "process.stdout.write(JSON.stringify({ expectedTop, settledTop, afterJumpTop, pendingAfterReset: sc._anchorSettleRaf }));"
    )
    assert abs(out["settledTop"] - out["expectedTop"]) <= 1
    assert out["afterJumpTop"] == 1600
    assert out["pendingAfterReset"] == 0


def test_stream_nested_and_multiline_link_defs_match_oneshot() -> None:
    cases = [
        (
            "> Quoted [q][r].\n>\n> [r]: /quote-url\n\nOutside [o][r].\n",
            'href="/quote-url"',
        ),
        (
            "Use [a][r].\n\n- item\n- [r]: /list-def-url\n\nAfter [r].\n",
            'href="/list-def-url"',
        ),
        (
            'Before [a][ref].\n\n[ref]: /url\n  "Multi line title"\n\n'
            "After [ref].\n",
            'title="Multi line title"',
        ),
        (
            "- first [a][r]\n- second [b][r]\n\n[r]: /lst\n",
            'href="/lst"',
        ),
        (
            "| A | B |\n|---|---|\n| [x][r] | 2 |\n\n[r]: /tbl\n",
            'href="/tbl"',
        ),
        (
            "- ![alt][img]\n\n[img]: /pic.png\n",
            'src="/pic.png"',
        ),
    ]
    import json

    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        f"const cases = {json.dumps(cases)};\n"
        "const failures = [];\n"
        "for (const [md, needle] of cases) {\n"
        "  const expected = renderMarkdown.blocks(md)\n"
        "    .map((b) => b.html).join('');\n"
        "  for (const step of [1, 3, 7]) {\n"
        "    const stream = renderMarkdown.createStream();\n"
        "    for (let i = step; i < md.length; i += step) {\n"
        "      stream.update(md.slice(0, i), (t) => t, true);\n"
        "    }\n"
        "    const got = stream.update(md, (t) => t, false)\n"
        "      .map((b) => b.html).join('');\n"
        "    if (got !== expected || !got.includes(needle)) {\n"
        "      failures.push({ md, step, got, expected });\n"
        "    }\n"
        "  }\n"
        "}\n"
        "process.stdout.write(JSON.stringify({ failures }));"
    )
    assert out["failures"] == []


def test_stale_running_sync_does_not_resurrect_settled_turns() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.appendUserMessage('hi', 't_done');\n"
        "feed.applyEvent({\n"
        "  kind: 'final', task_id: 't_done', seq: 2,\n"
        "  created_at: '2026-12-12T10:00:05Z',\n"
        "  payload: { text: 'final text' },\n"
        "});\n"
        "// Stale task_started / running sync from before completion.\n"
        "feed.applyEvent({\n"
        "  kind: 'task_started', task_id: 't_done', seq: 3,\n"
        "  payload: { status: 'running' },\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: 't_done', seq: 4,\n"
        "  payload: { state: 'running', started_at: '2026-12-12T10:00:01Z' },\n"
        "});\n"
        "const doneActive = feed.activeTasks.has('t_done');\n"
        "const doneTerm = feed.turns.get('t_done').terminal;\n"
        "// Blocked turn ignores stale running sync but accepts fresh resume.\n"
        "feed.appendUserMessage('wait', 't_blk');\n"
        "feed.applyEvent({\n"
        "  kind: 'final', task_id: 't_blk', seq: 5,\n"
        "  created_at: '2026-12-12T10:01:05Z',\n"
        "  payload: { text: 'blocked', alert_reason: 'blocked' },\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: 't_blk', seq: 6,\n"
        "  payload: { state: 'running', started_at: '2026-12-12T10:01:01Z' },\n"
        "});\n"
        "const staleBlkActive = feed.activeTasks.has('t_blk');\n"
        "feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: 't_blk', seq: 7,\n"
        "  payload: { state: 'running', started_at: '2026-12-12T10:02:00Z' },\n"
        "});\n"
        "const freshBlkActive = feed.activeTasks.has('t_blk');\n"
        "const freshBlkFlag = feed.turns.get('t_blk').isBlocked;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  doneActive, doneTerm, staleBlkActive, freshBlkActive, freshBlkFlag,\n"
        "}));"
    )
    assert out["doneActive"] is False
    assert out["doneTerm"] is True
    assert out["staleBlkActive"] is False
    assert out["freshBlkActive"] is True
    assert out["freshBlkFlag"] is False


def test_format_time_midnight_bucket_expires_immediately() -> None:
    """PR #93 R1: day-bucket memo must expire at local midnight, not +15s."""
    out = _run_node(
        f"import {{ formatTime }} from '{_STATIC}store.js';\n"
        "const RealDate = globalThis.Date;\n"
        "let fakeMs = new RealDate(2026, 11, 11, 23, 59, 59).getTime();\n"
        "class FakeDate extends RealDate {\n"
        "  constructor(...args) {\n"
        "    if (!args.length) super(fakeMs);\n"
        "    else super(...args);\n"
        "  }\n"
        "  static now() { return fakeMs; }\n"
        "}\n"
        "globalThis.Date = FakeDate;\n"
        "const before = formatTime(\n"
        "  new RealDate(2026, 11, 11, 23, 58, 0).toISOString(),\n"
        ");\n"
        "fakeMs = new RealDate(2026, 11, 12, 0, 0, 5).getTime();\n"
        "const justAfter = formatTime(\n"
        "  new RealDate(2026, 11, 12, 0, 0, 1).toISOString(),\n"
        ");\n"
        "globalThis.Date = RealDate;\n"
        "process.stdout.write(JSON.stringify({ before, justAfter }));"
    )
    assert out["before"] == "23:58"
    assert out["justAfter"] == "00:00"


def test_nested_code_blocks_register_pending_highlight_langs() -> None:
    """PR #93 R1: code fences nested in lists/blockquotes must register
    pendingLangs and carry :pending-hl in their block key."""
    out = _run_node(
        f"import {{ createMarkdownRenderer }} from '{_STATIC}markdown.js';\n"
        "const r = createMarkdownRenderer({ sanitize: (h) => h });\n"
        "const md = [\n"
        "  '- Example:\\n\\n  ```python\\n  x = 1\\n  ```\\n',\n"
        "  '> ```rust\\n> let y = 2;\\n> ```\\n',\n"
        "].join('\\n');\n"
        "const blocks = r.blocks(md);\n"
        "process.stdout.write(JSON.stringify(\n"
        "  blocks.map((b) => ({ langs: b.pendingLangs, key: b.key })),\n"
        "));"
    )
    assert "python" in out[0]["langs"]
    assert ":pending-hl" in out[0]["key"]
    assert "rust" in out[1]["langs"]
    assert ":pending-hl" in out[1]["key"]


def test_chromium_cdp_lazy_highlight_nested_and_busy_selection() -> None:
    """Real Chromium CDP regression for PR #93 lazy highlight races."""
    import asyncio
    import functools
    import http.server
    import subprocess
    import tempfile
    import threading
    import urllib.request
    from pathlib import Path

    import pytest
    import websockets

    from tests.support.browser import chromium_bin

    chromium = chromium_bin()
    if chromium is None:
        pytest.skip("chromium unavailable")
    static_dir = Path(_STATIC.replace("file://", "").rstrip("/"))
    gate = threading.Event()
    harness = r"""<!doctype html><html><head><meta charset="utf-8"></head>
<body><div id="host"></div><script type="module">
import { MarkdownStreamView } from '/stream_markdown.js';
import { loadLanguage } from '/highlight.js';
let blocks;
let busyView;
window.setupProbe = () => {
  const host = document.getElementById('host');
  const nested = new MarkdownStreamView(document, host);
  const listMd =
    '- Item:\n\n  ```python\n  x = 1\n  ```\n\n' +
    '  ```python\n  y = 2\n  ```\n';
  nested.update(listMd, false);
  busyView = new MarkdownStreamView(document, host);
  const twoMd =
    '```python\na = 1\n```\n\n```python\nb = 2\n```\n';
  busyView.update(twoMd, true);
  busyView.finish(twoMd);
  blocks = host.querySelectorAll('.code-block');
  const sel = window.getSelection();
  const range = document.createRange();
  range.selectNodeContents(blocks[2].querySelector('code'));
  sel.removeAllRanges();
  sel.addRange(range);
  return {
    count: blocks.length,
    pending: busyView.slots.every((s) => s.key.includes(':pending-hl')),
  };
};
window.finishProbe = async () => {
  await loadLanguage('python');
  await new Promise((r) => setTimeout(r, 30));
  const listHl = [blocks[0], blocks[1]].map(
    (b) => b.querySelector('code').innerHTML.includes('hljs-'),
  );
  const busyDuring = blocks[2]
    .querySelector('code').innerHTML.includes('hljs-');
  const freeHl = blocks[3]
    .querySelector('code').innerHTML.includes('hljs-');
  const sel = window.getSelection();
  sel.removeAllRanges();
  document.dispatchEvent(new Event('selectionchange'));
  await new Promise((r) => setTimeout(r, 30));
  const busyAfter = blocks[2]
    .querySelector('code').innerHTML.includes('hljs-');
  return { listHl, busyDuring, freeHl, busyAfter };
};
</script></body></html>"""

    class Handler(http.server.SimpleHTTPRequestHandler):
        def do_GET(self) -> None:
            if "hljs-python.js" in self.path:
                gate.wait(timeout=15)
            if self.path in ("/", "/index.html"):
                body = harness.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            super().do_GET()

        def log_message(self, *args: object) -> None:
            pass

    def _launch_chromium(prof: str) -> tuple[
        subprocess.Popen[str], str
    ]:
        proc = subprocess.Popen(
            [
                str(chromium), "--headless=new", "--no-sandbox",
                "--disable-gpu", "--disable-dev-shm-usage",
                "--remote-debugging-port=0", f"--user-data-dir={prof}",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.stderr is not None
        while True:
            line = proc.stderr.readline()
            if "DevTools listening on " in line:
                ws_url = line.split("DevTools listening on ", 1)[1].strip()
                return proc, ws_url
        raise RuntimeError("chromium exited before DevTools banner")

    def _page_ws_url(dbg: str) -> str:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{dbg}/json/list", timeout=10
        ) as resp:
            targets = json.loads(resp.read())
        return str(next(
            t["webSocketDebuggerUrl"]
            for t in targets
            if t["type"] == "page"
        ))

    async def _run() -> tuple[dict[str, object], dict[str, object]]:
        handler = functools.partial(Handler, directory=str(static_dir))
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory(prefix="pr93-hl-") as prof:
            proc, ws_url = await asyncio.to_thread(_launch_chromium, prof)
            try:
                dbg = ws_url.rsplit(":", 1)[1].split("/")[0]
                page_ws = await asyncio.to_thread(_page_ws_url, dbg)
                async with websockets.connect(page_ws) as ws:
                    mid = 0

                    async def cmd(
                        method: str, params: dict[str, Any] | None = None
                    ) -> dict[str, Any]:
                        nonlocal mid
                        mid += 1
                        await ws.send(json.dumps({
                            "id": mid, "method": method, "params": params or {},
                        }))
                        while True:
                            msg = json.loads(await ws.recv())
                            if msg.get("method") == "Runtime.exceptionThrown":
                                raise RuntimeError(str(msg["params"]))
                            if msg.get("id") == mid:
                                if "exceptionDetails" in msg.get("result", {}):
                                    raise RuntimeError(str(msg))
                                return cast(dict[str, Any], msg.get("result", {}))

                    await cmd("Page.enable")
                    await cmd("Runtime.enable")
                    await cmd("Page.navigate", {
                        "url": f"http://127.0.0.1:{port}/index.html",
                    })
                    for _ in range(100):
                        ready = await cmd("Runtime.evaluate", {
                            "expression":
                                "typeof window.setupProbe === 'function'",
                            "returnByValue": True,
                        })
                        if ready.get("result", {}).get("value"):
                            break
                        await asyncio.sleep(0.05)
                    setup = await cmd("Runtime.evaluate", {
                        "expression": "window.setupProbe()",
                        "returnByValue": True,
                    })
                    gate.set()
                    res = await cmd("Runtime.evaluate", {
                        "expression": "window.finishProbe()",
                        "awaitPromise": True,
                        "returnByValue": True,
                    })
                    return dict(setup["result"]["value"]), dict(
                        res["result"]["value"]
                    )
            finally:
                gate.set()
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                srv.shutdown()

    setup, out = asyncio.run(_run())
    assert setup == {"count": 4, "pending": True}
    assert out["listHl"] == [True, True]
    assert out["busyDuring"] is False
    assert out["freeHl"] is True
    assert out["busyAfter"] is True
