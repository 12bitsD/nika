"""Node FakeEl tests for ContextHudController, TTFT ticker, and /compact."""

from __future__ import annotations

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_hud_renders_levels_cache_and_skips_duplicate_dom_writes() -> None:
    out = _run_node(
        f"import {{ ContextHudController }} from '{_STATIC}context_hud.js';\n"
        "const win = { setTimeout: () => 1, clearTimeout: () => {} };\n"
        "const label = fakeDoc.getElementById('ctxHudLabel');\n"
        "let writes = 0;\n"
        "let curText = '';\n"
        "Object.defineProperty(label, 'textContent', {\n"
        "  get() { return curText; },\n"
        "  set(v) { writes += 1; curText = String(v); },\n"
        "});\n"
        "const hud = new ContextHudController(fakeDoc, win, {\n"
        "  api: async () => ({ ok: true, json: async () => ({}) }),\n"
        "});\n"
        "hud.target = { threadKey: 'web:a', specialist: 'main', sessionId: 's1' };\n"
        "const snap = (used, level, rate, source = 'usage+delta') => ({\n"
        "  session_id: 's1', specialist: 'main', has_session: true,\n"
        "  used_tokens: used, context_window: 100000, level, source,\n"
        "  last_call: { cache_hit_rate: rate },\n"
        "  totals: { total_tokens: used * 2, steps: 3, turns: 1, compactions: 0 },\n"
        "  can_compact: true,\n"
        "});\n"
        "hud.applyLive('s1', snap(30000, 'normal', 0.91));\n"
        "const normal = {\n"
        "  level: fakeDoc.getElementById('ctxHudBtn').dataset.level,\n"
        "  aria: fakeDoc.getElementById('ctxHudBar').getAttribute('aria-valuenow'),\n"
        "  label: label.textContent,\n"
        "  cache: fakeDoc.getElementById('ctxHudCache').textContent,\n"
        "  mobile: fakeDoc.getElementById('mCtxHudLabel').textContent,\n"
        "};\n"
        "const afterFirst = writes;\n"
        "for (let i = 0; i < 500; i++) hud.applyLive('s1', snap(30000, 'normal', 0.91));\n"
        "const dupWrites = writes - afterFirst;\n"
        "hud.applyLive('s1', snap(70000, 'warn', null, 'estimate'));\n"
        "const warn = {\n"
        "  level: fakeDoc.getElementById('ctxHudBtn').dataset.level,\n"
        "  cache: fakeDoc.getElementById('ctxHudCache').textContent,\n"
        "  title: fakeDoc.getElementById('ctxHudBtn').getAttribute('title'),\n"
        "};\n"
        "hud.applyLive('s1', snap(80000, 'critical', 2.5));\n"
        "hud.togglePopover();\n"
        "const pop = {\n"
        "  level: fakeDoc.getElementById('ctxHudBtn').dataset.level,\n"
        "  usage: fakeDoc.getElementById('ctxPopUsage').textContent,\n"
        "  cacheLast: fakeDoc.getElementById('ctxPopCacheLast').textContent,\n"
        "  cacheTotal: fakeDoc.getElementById('ctxPopCacheTotal').textContent,\n"
        "  open: !fakeDoc.getElementById('ctxHudPopover').classList.contains('hidden'),\n"
        "};\n"
        "process.stdout.write(JSON.stringify({ normal, dupWrites, warn, pop }));"
    )
    assert out["normal"] == {
        "level": "normal",
        "aria": "30",
        "label": "30%",
        "cache": "缓存 91%",
        "mobile": "30%",
    }
    assert out["dupWrites"] == 0
    assert out["warn"]["level"] == "warn"
    assert out["warn"]["cache"] == ""
    assert out["warn"]["title"].startswith("≈70.0k / 100.0k")
    assert out["pop"]["level"] == "critical"
    assert out["pop"]["usage"] == "80.0k / 100.0k (80%)"
    assert out["pop"]["cacheLast"] == "100%"
    assert out["pop"]["cacheTotal"] == "—"
    assert out["pop"]["open"] is True


def test_hud_discards_out_of_order_tab_switch_responses() -> None:
    """AT-10: A -> B -> A with B resolving last must keep A on screen."""
    out = _run_node(
        f"import {{ ContextHudController }} from '{_STATIC}context_hud.js';\n"
        "let timerFn = null;\n"
        "const win = {\n"
        "  setTimeout: (fn) => { timerFn = fn; return 1; },\n"
        "  clearTimeout: () => { timerFn = null; },\n"
        "};\n"
        "const pending = [];\n"
        "const hud = new ContextHudController(fakeDoc, win, {\n"
        "  api: (url) => new Promise((resolve) => pending.push({ url, resolve })),\n"
        "});\n"
        "const flushFetch = () => { const fn = timerFn; timerFn = null; fn?.(); };\n"
        "hud.setTarget('web:t', 'main', 'sidA');\n"
        "flushFetch();\n"
        "hud.setTarget('web:t', 'coder', 'sidB');\n"
        "flushFetch();\n"
        "hud.setTarget('web:t', 'main', 'sidA');\n"
        "flushFetch();\n"
        "const forRole = (role) => pending.filter((p) => p.url.includes('specialist=' + role));\n"
        "const aCalls = forRole('main');\n"
        "const bCalls = forRole('coder');\n"
        "const mk = (sid, spec, used) => ({\n"
        "  ok: true,\n"
        "  json: async () => ({\n"
        "    session_id: sid, specialist: spec, has_session: true,\n"
        "    used_tokens: used, context_window: 100000, level: 'normal',\n"
        "    totals: {},\n"
        "  }),\n"
        "});\n"
        "await aCalls[1].resolve(mk('sidA', 'main', 12000));\n"
        "await new Promise((r) => setImmediate(r));\n"
        "await bCalls[0].resolve(mk('sidB', 'coder', 88888));\n"
        "await aCalls[0].resolve(mk('sidA', 'main', 5000));\n"
        "await new Promise((r) => setImmediate(r));\n"
        "process.stdout.write(JSON.stringify({\n"
        "  label: fakeDoc.getElementById('ctxHudLabel').textContent,\n"
        "  aria: fakeDoc.getElementById('ctxHudBar').getAttribute('aria-valuenow'),\n"
        "}));"
    )
    assert out == {"label": "12%", "aria": "12"}


def test_hud_isolates_specialists_consult_and_history_replay() -> None:
    """AT-09 / INV-9 / INV-20: non-focused roles & replay never hijack HUD."""
    out = _run_node(
        f"import {{ ContextHudController }} from '{_STATIC}context_hud.js';\n"
        f"import {{ AgentBar }} from '{_STATIC}agent_bar.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const win = { setTimeout: () => 1, clearTimeout: () => {} };\n"
        "const toasts = [];\n"
        "const hud = new ContextHudController(fakeDoc, win, {\n"
        "  api: async () => ({ ok: true, json: async () => ({}) }),\n"
        "  notify: (msg, sid) => toasts.push(sid + ':' + msg),\n"
        "});\n"
        "const bar = new AgentBar(fakeDoc, new FakeEl(), { onFocus: () => {} });\n"
        "bar.load({\n"
        "  focus_specialist: 'main',\n"
        "  agents: [\n"
        "    { specialist: 'main', session_id: 'sidMain' },\n"
        "    { specialist: 'eval', session_id: 'sidEval' },\n"
        "  ],\n"
        "});\n"
        "bar.applyEvent({\n"
        "  kind: 'task_started', specialist: 'eval', session_id: 'sidConsult',\n"
        "  payload: { kind: 'consult' },\n"
        "});\n"
        "bar.applyEvent({\n"
        "  kind: 'text_delta', specialist: 'eval', session_id: 'sidConsult',\n"
        "  payload: { delta: 'blind review' },\n"
        "});\n"
        "const evalSid = bar.sessions.get('eval');\n"
        "const snap = (sid, spec, used, comps = 0) => ({\n"
        "  session_id: sid, specialist: spec, has_session: true,\n"
        "  used_tokens: used, context_window: 100000, level: 'normal',\n"
        "  totals: { compactions: comps },\n"
        "});\n"
        "hud.setTarget('web:t', 'main', 'sidMain');\n"
        "hud.applyLive('sidMain', snap('sidMain', 'main', 10000));\n"
        "hud.applyLive('sidCoder', snap('sidCoder', 'coder', 90000, 1));\n"
        "hud.applyLive('sidConsult', snap('sidConsult', 'eval', 95000, 1));\n"
        "const afterOthers = fakeDoc.getElementById('ctxHudLabel').textContent;\n"
        "hud.applyLive('sidMain', snap('sidMain', 'main', 11000, 1));\n"
        "hud.applyLive('sidMain', snap('sidMain', 'main', 11000, 1));\n"
        "hud.applyLive('sidMain', snap('sidMain', 'main', 5000, 1), { replaying: true });\n"
        "const afterReplay = fakeDoc.getElementById('ctxHudLabel').textContent;\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onContext: (sid, ctx, opts) => hud.applyLive(sid, ctx, opts),\n"
        "});\n"
        "feed.replaying = true;\n"
        "feed.applyEvent({\n"
        "  kind: 'final', task_id: 'old', session_id: 'sidMain', specialist: 'main',\n"
        "  payload: { text: 'old', context: snap('sidMain', 'main', 2000, 9) },\n"
        "});\n"
        "feed.applyEvent({ kind: 'state_sync', session_id: 'sidMain', payload: { state: 'notice', transient: true, text: '🗜️ 已整理上下文 ×9' } });\n"
        "const afterFeedReplay = fakeDoc.getElementById('ctxHudLabel').textContent;\n"
        "const transientLines = feed.sysLines.filter((l) => l.el.textContent.includes('×9')).length;\n"
        "hud.setTarget('web:t', 'eval', evalSid);\n"
        "const evalLabel = fakeDoc.getElementById('ctxHudLabel').textContent;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  evalSid, afterOthers, afterReplay, afterFeedReplay, evalLabel, toasts, transientLines,\n"
        "}));"
    )
    assert out["evalSid"] == "sidEval"
    assert out["afterOthers"] == "10%"
    assert out["afterReplay"] == "11%"
    assert out["afterFeedReplay"] == "11%"
    assert out["evalLabel"] == "0%"
    assert out["toasts"] == ["sidMain:🗜️ 已整理上下文 ×1"]
    assert out["transientLines"] == 0


def test_ttft_waiting_timer_lifecycle_and_replay() -> None:
    """INV-4 / INV-12 / INV-14: timers only run while awaiting first token.

    Two intervals run pre-first-token (TurnSteps waiting label + FeedView
    dispatch stopwatch); both must stop on first delta, final, and reset.
    """
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const intervals = new Map();\n"
        "let nextId = 1;\n"
        "globalThis.setInterval = (fn, ms) => { const id = nextId++; intervals.set(id, fn); return id; };\n"
        "globalThis.clearInterval = (id) => { intervals.delete(id); };\n"
        "const waitingLabels = [];\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onWaitingFirstToken: (spec, sec) => waitingLabels.push(sec.toFixed(1)),\n"
        "});\n"
        "const emit = (kind, payload) => feed.applyEvent({\n"
        "  kind, payload, task_id: 't1', session_id: 's1', specialist: 'main', seq: 1,\n"
        "});\n"
        "emit('step', { step: 1, status: 'running' });\n"
        "const activeAfterStart = intervals.size;\n"
        "const fn = [...intervals.values()][0];\n"
        "fn();\n"
        "const tickLabel = feed.turns.get('t1').steps.toggle.textContent;\n"
        "emit('text_delta', { step: 1, delta: 'hi', ttft_ms: 320.4, turn_ttft_ms: 320.4 });\n"
        "const activeAfterDelta = intervals.size;\n"
        "const frozenLabel = feed.turns.get('t1').steps.toggle.textContent;\n"
        "emit('final', { text: 'hi', telemetry: '🐾 首字 0.3s · 1.0s', ttft_ms: 320.4 });\n"
        "const activeAfterFinal = intervals.size;\n"
        "const settledLabel = feed.turns.get('t1').steps.toggle.textContent;\n"
        "emit('step', { step: 1, status: 'running' });\n"
        "const t2 = makeFeedView(FeedView, {});\n"
        "t2.applyEvent({ kind: 'step', task_id: 't2', payload: { step: 1, status: 'running' } });\n"
        "const activeBeforeReset = intervals.size;\n"
        "t2.reset();\n"
        "const activeAfterReset = intervals.size;\n"
        "const t3 = makeFeedView(FeedView, {});\n"
        "t3.replaying = true;\n"
        "t3.applyEvent({ kind: 'final', task_id: 't3', payload: { text: 'ok', ttft_ms: 450, telemetry: '🐾 首字 0.5s' } });\n"
        "const replayLabel = t3.turns.get('t3').steps.toggle.textContent;\n"
        "const t4 = makeFeedView(FeedView, {});\n"
        "t4.replaying = true;\n"
        "t4.applyEvent({ kind: 'final', task_id: 't4', payload: { text: 'old', telemetry: '🐾 2.0s' } });\n"
        "const legacyHasTtft = (t4.turns.get('t4').steps.toggle.textContent || '').includes('TTFT');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  activeAfterStart, tickLabel, activeAfterDelta, frozenLabel,\n"
        "  activeAfterFinal, settledLabel, activeBeforeReset, activeAfterReset,\n"
        "  replayLabel, legacyHasTtft, finalIntervals: intervals.size,\n"
        "}));"
    )
    assert out["activeAfterStart"] == 2
    assert "等待首字 0.0s…" in out["tickLabel"]
    assert out["activeAfterDelta"] == 0
    assert "TTFT 0.3s" in out["frozenLabel"]
    assert out["activeAfterFinal"] == 0
    assert out["settledLabel"] == "▸ 1 step · TTFT 0.3s · done"
    assert out["activeBeforeReset"] == 2
    assert out["activeAfterReset"] == 0
    assert out["replayLabel"] == "▸ 1 step · TTFT 0.5s · done"
    assert out["legacyHasTtft"] is False
    assert out["finalIntervals"] == 0


def test_slash_compact_registration_and_path_passthrough() -> None:
    """AT-23: /compact runs action; /compact/notes.md passes through to LLM."""
    out = _run_node(
        f"import {{ SlashCommandRouter }} from '{_STATIC}slash_commands.js';\n"
        f"import {{ buildSlashDefinitions, buildRootCommands }} from '{_STATIC}palette_items.js';\n"
        "const calls = [];\n"
        "const defs = buildSlashDefinitions({ compactContext: () => calls.push('def') });\n"
        "const roots = buildRootCommands(\n"
        "  () => ({ specialist: 'main' }),\n"
        "  { compactContext: () => calls.push('root') },\n"
        ");\n"
        "const router = new SlashCommandRouter(null, {\n"
        "  compactContext: () => calls.push('router'),\n"
        "  slashCommands: () => defs,\n"
        "  notify: (m) => calls.push(m),\n"
        "});\n"
        "const pathRes = router.execute('/compact/notes.md');\n"
        "const fileRes = router.execute('/compact.py');\n"
        "const cmdRes = router.execute('/compact');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  pathRes, fileRes, cmdRes, calls,\n"
        "  inSlash: defs.some((d) => d.cmd === '/compact'),\n"
        "  inRoot: roots.some((d) => d.hint === '/compact'),\n"
        "}));"
    )
    assert out["pathRes"] is False
    assert out["fileRes"] is False
    assert out["cmdRes"] == "handled"
    assert out["calls"] == ["router"]
    assert out["inSlash"] is True
    assert out["inRoot"] is True


def test_hud_renders_untrusted_model_alias_as_plain_text() -> None:
    """AT-25: model alias with HTML payload is assigned via textContent only."""
    payload = '<img src=x onerror="window.__pwned=1">'
    out = _run_node(
        f"import {{ ContextHudController }} from '{_STATIC}context_hud.js';\n"
        "const win = { setTimeout: () => 1, clearTimeout: () => {} };\n"
        "const hud = new ContextHudController(fakeDoc, win, {\n"
        "  api: async () => ({ ok: true, json: async () => ({}) }),\n"
        "});\n"
        "hud.target = { threadKey: 'web:t', specialist: 'main', sessionId: 's1' };\n"
        f"hud.applyLive('s1', {{ session_id: 's1', specialist: 'main', model: {payload!r}, used_tokens: 100, context_window: 1000 }});\n"
        "hud.togglePopover();\n"
        "const el = fakeDoc.getElementById('ctxPopModel');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  text: el.textContent, html: el.innerHTML, imgs: el.querySelectorAll('img').length,\n"
        "}));"
    )
    assert out["text"] == payload
    assert out["html"] == ""
    assert out["imgs"] == 0


def test_hud_drops_stale_http_snapshot_and_bounds_session_cache() -> None:
    """Blind-review P2-5: older updated_seq must not roll back live state."""
    out = _run_node(
        f"import {{ ContextHudController }} from '{_STATIC}context_hud.js';\n"
        "const win = { setTimeout: () => 1, clearTimeout: () => {} };\n"
        "const hud = new ContextHudController(fakeDoc, win, {\n"
        "  api: async () => ({ ok: true, json: async () => ({}) }),\n"
        "});\n"
        "hud.target = { threadKey: 'web:t', specialist: 'main', sessionId: 's1' };\n"
        "hud.applyLive('s1', { session_id: 's1', specialist: 'main', used_tokens: 200, context_window: 1000, updated_seq: 50, totals: { compactions: 2 } });\n"
        "hud.storeSnapshot({ session_id: 's1', specialist: 'main', used_tokens: 900, context_window: 1000, updated_seq: 40, totals: { compactions: 1 } });\n"
        "const kept = hud.bySession.get('s1');\n"
        "for (let i = 0; i < 80; i++) {\n"
        "  hud.storeSnapshot({ session_id: 'sx' + i, specialist: 'coder', used_tokens: 1, updated_seq: 1 });\n"
        "}\n"
        "process.stdout.write(JSON.stringify({ keptUsed: kept.used_tokens, size: hud.bySession.size, hasS1: hud.bySession.has('s1') }));"
    )
    assert out["keptUsed"] == 200
    assert out["size"] <= 64


def test_hud_apply_live_drops_stale_updated_seq() -> None:
    out = _run_node(
        f"import {{ ContextHudController }} from '{_STATIC}context_hud.js';\n"
        "const win = { setTimeout: () => 1, clearTimeout: () => {} };\n"
        "const notices = [];\n"
        "const snap = (used, seq, compactions = 0) => ({\n"
        "  session_id: 's1', specialist: 'main', has_session: true,\n"
        "  used_tokens: used, context_window: 100000, level: 'normal',\n"
        "  updated_seq: seq, totals: { compactions },\n"
        "});\n"
        "const hud = new ContextHudController(fakeDoc, win, {\n"
        "  api: async () => ({ ok: true, json: async () => ({}) }),\n"
        "  notify: (msg) => notices.push(msg),\n"
        "});\n"
        "hud.target = { threadKey: 'web:t', specialist: 'main', sessionId: 's1' };\n"
        "hud.storeSnapshot(snap(20000, 500));\n"
        "hud.applyLive('s1', snap(85000, 480));\n"
        "const afterHttpThenSse = {\n"
        "  used: hud.bySession.get('s1').used_tokens,\n"
        "  aria: fakeDoc.getElementById('ctxHudBar').getAttribute('aria-valuenow'),\n"
        "};\n"
        "const hud2 = new ContextHudController(fakeDoc, win, {\n"
        "  api: async () => ({ ok: true, json: async () => ({}) }),\n"
        "  notify: (msg) => notices.push(msg),\n"
        "});\n"
        "hud2.target = { threadKey: 'web:t', specialist: 'main', sessionId: 's1' };\n"
        "hud2.applyLive('s1', snap(20000, 500));\n"
        "hud2.applyLive('s1', snap(85000, 480, 1));\n"
        "hud2.applyLive('s1', snap(21000, 500));\n"
        "const afterSseThenSse = hud2.bySession.get('s1').used_tokens;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  afterHttpThenSse, afterSseThenSse, notices,\n"
        "}));"
    )
    assert out["afterHttpThenSse"] == {"used": 20000, "aria": "20"}
    assert out["afterSseThenSse"] == 21000
    assert out["notices"] == []
