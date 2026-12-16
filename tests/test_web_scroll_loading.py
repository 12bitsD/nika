"""Long-feed one-click bottom settle and delayed slow-session loading contracts."""

from __future__ import annotations

from support import STATIC_URI as _STATIC
from support import run_web_module as _run_node


def test_bottom_settle_tracks_height_growth_and_stops_when_quiet() -> None:
    out = _run_node(
        f"import {{ initialBottomSettle, stepBottomSettle }} from '{_STATIC}scroll_state.js';\n"
        "let s = initialBottomSettle(0);\n"
        "const f1 = stepBottomSettle(s, { now: 16, height: 8000, distance: 900 });\n"
        "const f2 = stepBottomSettle(f1, { now: 32, height: 14000, distance: 0 });\n"
        "const f3 = stepBottomSettle(f2, { now: 180, height: 14800, distance: 800 });\n"
        "const f4 = stepBottomSettle(f3, { now: 196, height: 14800, distance: 0 });\n"
        "const f5 = stepBottomSettle(f4, { now: 500, height: 14800, distance: 0 });\n"
        "const cancelled = stepBottomSettle(initialBottomSettle(0), { now: 50, height: 1000, distance: 500, following: false });\n"
        "const capped = stepBottomSettle(initialBottomSettle(0), { now: 3000, height: 1000, distance: 500 });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  f1Follow: f1.follow, f2Done: f2.done, f3Follow: f3.follow, f4Active: f4.active,\n"
        "  f5Done: f5.done, f5Active: f5.active, cancelledDone: cancelled.done, cappedDone: capped.done,\n"
        "}));"
    )
    assert out["f1Follow"] is True
    assert out["f2Done"] is False
    assert out["f3Follow"] is True
    assert out["f4Active"] is True
    assert out["f5Done"] is True
    assert out["f5Active"] is False
    assert out["cancelledDone"] is True
    assert out["cappedDone"] is True


def test_pill_click_reaches_growing_bottom_and_wheel_up_cancels() -> None:
    out = _run_node(
        f"import {{ SmartScrollController }} from '{_STATIC}smart_scroll.js';\n"
        "const rafQueue = [];\n"
        "let now = 0;\n"
        "let reduced = false;\n"
        "const win = {\n"
        "  addEventListener() {},\n"
        "  requestAnimationFrame: (fn) => { rafQueue.push(fn); return rafQueue.length; },\n"
        "  cancelAnimationFrame() {},\n"
        "  performance: { now: () => now },\n"
        "  matchMedia: (q) => ({ matches: q.includes('reduced-motion') ? reduced : false }),\n"
        "};\n"
        "let roCallback = null;\n"
        "const observed = [];\n"
        "globalThis.ResizeObserver = class {\n"
        "  constructor(cb) { roCallback = cb; }\n"
        "  observe(el) { observed.push(el); }\n"
        "  unobserve() {}\n"
        "};\n"
        "const parent = new FakeEl('div');\n"
        "const el = new FakeEl('main');\n"
        "parent.appendChild(el);\n"
        "const inner = new FakeEl('div');\n"
        "inner.className = 'feed-inner';\n"
        "el.appendChild(inner);\n"
        "el.isConnected = true;\n"
        "el.clientHeight = 600;\n"
        "el.scrollHeight = 9000;\n"
        "el.scrollTop = 500;\n"
        "el.lastTopInit = 500;\n"
        "const smoothCalls = [];\n"
        "el.scrollTo = (opts) => { smoothCalls.push(opts.behavior); el.scrollTop = opts.top; };\n"
        "const doc = { ...fakeDoc, defaultView: win };\n"
        "const sc = new SmartScrollController(doc, el);\n"
        "sc.lastTop = 500;\n"
        "sc.pinned = false;\n"
        "sc.observeContent(inner);\n"
        "const observedInner = observed.includes(inner);\n"
        "sc.pill.listeners.click();\n"
        "const topAfterClick = el.scrollTop;\n"
        "const maxAfterClick = el.scrollHeight - el.clientHeight;\n"
        "const pump = (frames = 4) => {\n"
        "  for (let i = 0; i < frames && rafQueue.length; i++) {\n"
        "    now += 16;\n"
        "    const fn = rafQueue.shift();\n"
        "    fn();\n"
        "  }\n"
        "};\n"
        "el.scrollHeight = 14500;\n"
        "pump(3);\n"
        "const topAfterGrowth = el.scrollTop;\n"
        "const maxAfterGrowth = el.scrollHeight - el.clientHeight;\n"
        "const pinnedAfterGrowth = sc.pinned;\n"
        "el.scrollTop = maxAfterGrowth;\n"
        "sc.lastTop = maxAfterGrowth;\n"
        "el.listeners.wheel({ deltaY: -120 });\n"
        "const modeAfterWheel = sc.mode;\n"
        "const settleAfterWheel = sc._settle.active;\n"
        "el.scrollHeight = 16000;\n"
        "pump(4);\n"
        "const topAfterWheelGrowth = el.scrollTop;\n"
        "sc.pinned = true;\n"
        "el.scrollTop = 16000 - 600;\n"
        "el.scrollHeight = 17000;\n"
        "roCallback();\n"
        "const topAfterContentResize = el.scrollTop;\n"
        "sc.pinned = false;\n"
        "sc.restore(0);\n"
        "reduced = true;\n"
        "el.scrollTop = 12000;\n"
        "sc.scrollToBottom(true, { settle: true });\n"
        "const smoothWhenReduced = smoothCalls.length;\n"
        "sc.cancelBottomSettle();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  observedInner, topAfterClick, maxAfterClick, topAfterGrowth, maxAfterGrowth,\n"
        "  pinnedAfterGrowth, modeAfterWheel, settleAfterWheel, topAfterWheelGrowth,\n"
        "  topAfterContentResize, smoothCalls, smoothWhenReduced,\n"
        "}));"
    )
    assert out["observedInner"] is True
    assert out["topAfterClick"] >= out["maxAfterClick"] == 8400
    assert out["topAfterGrowth"] >= out["maxAfterGrowth"] == 13900
    assert out["topAfterGrowth"] > out["topAfterClick"]
    assert out["pinnedAfterGrowth"] is True
    assert out["modeAfterWheel"] == "READING"
    assert out["settleAfterWheel"] is False
    assert out["topAfterWheelGrowth"] == out["maxAfterGrowth"]
    assert out["topAfterContentResize"] >= 16400
    assert out["smoothCalls"] == []
    assert out["smoothWhenReduced"] == 0


def test_slow_session_loading_delay_fast_switch_and_session_cleanup() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ ThreadSession }} from '{_STATIC}session.js';\n"
        "const timers = new Map();\n"
        "let nextId = 1;\n"
        "const win = {\n"
        "  setTimeout: (fn, ms) => { const id = nextId++; timers.set(id, { fn, ms }); return id; },\n"
        "  clearTimeout: (id) => { timers.delete(id); },\n"
        "};\n"
        "const origClear = globalThis.clearTimeout;\n"
        "globalThis.clearTimeout = win.clearTimeout;\n"
        "const doc = { ...fakeDoc, defaultView: win };\n"
        "const root = new FakeEl('main');\n"
        "root.removeAttribute = (k) => { delete root.attrs[k]; delete root[k]; };\n"
        "const feed = makeFeedView(FeedView, {}, root);\n"
        "feed.doc = doc;\n"
        "feed.reset();\n"
        "feed.setHistoryLoading(true);\n"
        "const delayMs = [...timers.values()][0]?.ms;\n"
        "feed.applyHistory([{ task_id: 't1', kind: 'ingress', specialist: 'main', status: 'done', prompt: 'hi', first_seq: 1, last_seq: 1 }], []);\n"
        "const fastFlashed = Boolean(feed.loadingEl) || root.classList.contains('is-history-loading');\n"
        "feed.reset();\n"
        "feed.setHistoryLoading(true);\n"
        "const pending = [...timers.entries()][0];\n"
        "timers.delete(pending[0]);\n"
        "pending[1].fn();\n"
        "const slowVisible = Boolean(feed.loadingEl) && root.classList.contains('is-history-loading');\n"
        "const busyAttr = root.getAttribute('aria-busy');\n"
        "const label = feed.loadingEl?.textContent || '';\n"
        "feed.setHistoryLoading(false);\n"
        "const clearedAfterDone = !feed.loadingEl && !root.classList.contains('is-history-loading') && root.getAttribute('aria-busy') === null;\n"
        "feed.setHistoryLoading(true);\n"
        "feed.reset();\n"
        "const timersAfterSwitch = timers.size;\n"
        "globalThis.clearTimeout = origClear;\n"
        "const loadingEvents = [];\n"
        "const okSession = new ThreadSession({\n"
        "  fetchImpl: async () => ({ ok: true, json: async () => ({ turns: [], events: [] }) }),\n"
        "  eventSourceFactory: () => ({ close() {} }),\n"
        "});\n"
        "await okSession.open('web:1', {\n"
        "  onHistory() {}, onEvent() {}, onConnState() {}, onError() {},\n"
        "  onLoadingChange: (v) => loadingEvents.push('ok:' + v),\n"
        "});\n"
        "okSession.close();\n"
        "const failSession = new ThreadSession({\n"
        "  fetchImpl: async () => ({ ok: false, status: 500 }),\n"
        "  eventSourceFactory: () => ({ close() {} }),\n"
        "});\n"
        "await failSession.open('web:2', {\n"
        "  onHistory() {}, onEvent() {}, onConnState() {}, onError() {},\n"
        "  onLoadingChange: (v) => loadingEvents.push('fail:' + v),\n"
        "});\n"
        "failSession.close();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  delayMs, fastFlashed, slowVisible, busyAttr, label, clearedAfterDone,\n"
        "  timersAfterSwitch, loadingEvents,\n"
        "}));"
    )
    assert out["delayMs"] == 180
    assert out["fastFlashed"] is False
    assert out["slowVisible"] is True
    assert out["busyAttr"] == "true"
    assert "正在加载会话" in out["label"]
    assert out["clearedAfterDone"] is True
    assert out["timersAfterSwitch"] == 0
    assert out["loadingEvents"] == ["ok:True", "ok:False", "fail:True", "fail:False"] or out["loadingEvents"] == ["ok:true", "ok:false", "fail:true", "fail:false"]
