"""Long-feed one-click bottom settle and delayed slow-session loading contracts."""

from __future__ import annotations

from support import REPO_ROOT
from support import STATIC_URI as _STATIC
from support import run_web_module as _run_node


def test_bottom_settle_tracks_height_growth_and_stops_when_quiet() -> None:
    out = _run_node(
        f"import {{ initialBottomSettle, stepBottomSettle }} from '{_STATIC}scroll_state.js';\n"
        "const s = initialBottomSettle(0);\n"
        "const f1 = stepBottomSettle(s, { now: 16, height: 8000, distance: 900 });\n"
        "const f2 = stepBottomSettle(f1, { now: 32, height: 14000, distance: 0 });\n"
        "const f3 = stepBottomSettle(f2, { now: 180, height: 14800, distance: 800 });\n"
        "const f4 = stepBottomSettle(f3, { now: 196, height: 14800, distance: 0 });\n"
        "const f5 = stepBottomSettle(f4, { now: 500, height: 14800, distance: 0 });\n"
        "const cancelled = stepBottomSettle(initialBottomSettle(0), { now: 50, height: 1000, distance: 500, following: false });\n"
        "const capped = stepBottomSettle(initialBottomSettle(0), { now: 3000, height: 1000, distance: 500 });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  f1Follow: f1?.follow, f2Active: Boolean(f2?.active), f3Follow: f3?.follow,\n"
        "  f4Active: Boolean(f4?.active), f5Done: f5 === null, cancelledDone: cancelled === null,\n"
        "  cappedActive: capped?.active ?? false,\n"
        "}));"
    )
    assert out["f1Follow"] is True
    assert out["f2Active"] is True
    assert out["f3Follow"] is True
    assert out["f4Active"] is True
    assert out["f5Done"] is True
    assert out["cancelledDone"] is True
    assert out["cappedActive"] is False


def test_pill_click_survives_layout_jitter_and_wheel_up_cancels() -> None:
    out = _run_node(
        f"import {{ SmartScrollController }} from '{_STATIC}smart_scroll.js';\n"
        "const rafQueue = [];\n"
        "let now = 0;\n"
        "const winListeners = new Map();\n"
        "const win = {\n"
        "  addEventListener: (t, fn) => winListeners.set(t, fn),\n"
        "  requestAnimationFrame: (fn) => { rafQueue.push(fn); return rafQueue.length; },\n"
        "  cancelAnimationFrame() {},\n"
        "  performance: { now: () => now },\n"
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
        "const doc = { ...fakeDoc, defaultView: win };\n"
        "const sc = new SmartScrollController(doc, el);\n"
        "sc.lastTop = 500;\n"
        "sc.unpin();\n"
        "sc.observeContent();\n"
        "const observedInner = observed.includes(inner);\n"
        "sc.pill.listeners.click();\n"
        "const topAfterClick = el.scrollTop;\n"
        "const maxAfterClick = el.scrollHeight - el.clientHeight;\n"
        "const pump = (frames = 4) => {\n"
        "  for (let i = 0; i < frames && rafQueue.length; i++) {\n"
        "    now += 16;\n"
        "    rafQueue.shift()();\n"
        "  }\n"
        "};\n"
        "// Frame 1: programmatic rAF guard clears; simulate native scroll anchoring\n"
        "// + content-visibility materialization shifting scrollTop UP without gesture.\n"
        "pump(1);\n"
        "el.scrollTop = el.scrollHeight - el.clientHeight - 260;\n"
        "el.scrollHeight = 14500;\n"
        "sc.onScroll();\n"
        "const pinnedDuringJitter = sc.pinned;\n"
        "const settleDuringJitter = sc._settle.active;\n"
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
        "process.stdout.write(JSON.stringify({\n"
        "  observedInner, topAfterClick, maxAfterClick, pinnedDuringJitter, settleDuringJitter,\n"
        "  topAfterGrowth, maxAfterGrowth, pinnedAfterGrowth, modeAfterWheel,\n"
        "  settleAfterWheel, topAfterWheelGrowth, topAfterContentResize,\n"
        "}));"
    )
    assert out["observedInner"] is True
    assert out["topAfterClick"] >= out["maxAfterClick"] == 8400
    assert out["pinnedDuringJitter"] is True
    assert out["settleDuringJitter"] is True
    assert out["topAfterGrowth"] >= out["maxAfterGrowth"] == 13900
    assert out["topAfterGrowth"] > out["topAfterClick"]
    assert out["pinnedAfterGrowth"] is True
    assert out["modeAfterWheel"] == "READING"
    assert out["settleAfterWheel"] is False
    assert out["topAfterWheelGrowth"] == out["maxAfterGrowth"]
    assert out["topAfterContentResize"] >= 16400


def test_settle_gestures_tap_safety_unpin_and_drag_exit() -> None:
    out = _run_node(
        f"import {{ SmartScrollController }} from '{_STATIC}smart_scroll.js';\n"
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const rafQueue = [];\n"
        "const winListeners = new Map();\n"
        "const docListeners = new Map();\n"
        "const win = {\n"
        "  addEventListener: (t, fn) => winListeners.set(t, fn),\n"
        "  requestAnimationFrame: (fn) => { rafQueue.push(fn); return rafQueue.length; },\n"
        "  cancelAnimationFrame() {},\n"
        "  performance: { now: () => 100 },\n"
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
        "const board = new FakeEl('div');\n"
        "board.className = 'dispatch-board';\n"
        "const inner = new FakeEl('div');\n"
        "inner.className = 'feed-inner';\n"
        "el.append(board, inner);\n"
        "el.isConnected = true;\n"
        "el.clientHeight = 600;\n"
        "el.scrollHeight = 9000;\n"
        "el.scrollTop = 1000;\n"
        "el.getBoundingClientRect = () => ({ right: 800, top: 0, bottom: 600 });\n"
        "const doc = {\n"
        "  ...fakeDoc,\n"
        "  defaultView: win,\n"
        "  addEventListener: (t, fn) => docListeners.set(t, fn),\n"
        "};\n"
        "const sc = new SmartScrollController(doc, el);\n"
        "sc.lastTop = 1000;\n"
        "sc.observeContent();\n"
        "const observedBoard = observed.includes(board);\n"
        "sc.pill.listeners.click();\n"
        "sc.follow();\n"
        "sc.scrollToBottom();\n"
        "const settleKeptByStreaming = sc._settle.active;\n"
        "el.scrollTop = el.scrollHeight - el.clientHeight;\n"
        "el.scrollHeight = 9600;\n"
        "roCallback();\n"
        "const topAfterBoardGrowth = el.scrollTop;\n"
        "// Stationary touch tap (e.g. copy button / step header) must NOT unpin.\n"
        "sc.pill.listeners.click();\n"
        "el.scrollTop = el.scrollHeight - el.clientHeight;\n"
        "el.listeners.touchstart({ touches: [{ clientY: 300 }] });\n"
        "const pinnedAfterTap = sc.pinned;\n"
        "const settleAfterTap = sc._settle.active;\n"
        "// Real upward finger move (even 1px during settle) cancels follow.\n"
        "el.listeners.touchmove({ touches: [{ clientY: 301 }] });\n"
        "const settleAfterTouchMove = sc._settle.active;\n"
        "const modeAfterTouchMove = sc.mode;\n"
        "sc.pill.listeners.click();\n"
        "el.scrollTop = el.scrollHeight - el.clientHeight;\n"
        "el.listeners.wheel({ deltaY: -0.4 });\n"
        "const modeAfterSlowWheel = sc.mode;\n"
        "const settleAfterSlowWheel = sc._settle.active;\n"
        "// Explicit unpin via locateTurn / #anchor must not re-pin on smooth glide.\n"
        "const feed = makeFeedView(FeedView, {}, el);\n"
        "feed.scroller.doc = doc;\n"
        "feed.scroller.state = { ...feed.scroller.state, lastGesture: 'DOWN' };\n"
        "feed.scroller.scrollToBottom({ settle: true });\n"
        "const view = feed.ensureTurn('d1', 'main', 's1');\n"
        "view.updateDispatch({ taskId: 'd1', sender: 'main', status: 'done' }, {});\n"
        "feed.locateTurn('d1');\n"
        "const lastGestureAfterLocate = feed.scroller.state.lastGesture;\n"
        "feed.scroller.lastTop = el.scrollHeight - el.clientHeight - 30;\n"
        "el.scrollTop = el.scrollHeight - el.clientHeight - 4;\n"
        "feed.scroller.onScroll();\n"
        "const pinnedAfterGlideNearBottom = feed.scroller.pinned;\n"
        "feed.scroller.scrollToBottom({ settle: true });\n"
        "const link = new FakeEl('a');\n"
        "link.setAttribute('href', '#sec1');\n"
        "el.listeners.click({ target: link, preventDefault() {} });\n"
        "const pinnedAfterHash = feed.scroller.pinned;\n"
        "// Scrollbar drag: no overflow -> no DRAGGING; blur outside window exits.\n"
        "const noOverflowEl = new FakeEl('main');\n"
        "noOverflowEl.clientHeight = 600;\n"
        "noOverflowEl.scrollHeight = 600;\n"
        "const scShort = new SmartScrollController(doc, noOverflowEl);\n"
        "noOverflowEl.listeners.pointerdown({ pointerType: 'mouse', button: 0, clientX: 795 });\n"
        "const modeNoOverflow = scShort.mode;\n"
        "const dragEl = new FakeEl('main');\n"
        "dragEl.clientHeight = 600;\n"
        "dragEl.scrollHeight = 4000;\n"
        "dragEl.getBoundingClientRect = () => ({ right: 800, top: 0, bottom: 600 });\n"
        "const scDrag = new SmartScrollController(doc, dragEl);\n"
        "dragEl.listeners.pointerdown({ pointerType: 'mouse', button: 0, clientX: 795 });\n"
        "const modeOnTrack = scDrag.mode;\n"
        "winListeners.get('blur')();\n"
        "const modeAfterBlur = scDrag.mode;\n"
        "dragEl.listeners.pointerdown({ pointerType: 'mouse', button: 0, clientX: 795 });\n"
        "docListeners.get('pointerup')();\n"
        "const modeAfterDocPointerUp = scDrag.mode;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  observedBoard, settleKeptByStreaming, topAfterBoardGrowth,\n"
        "  pinnedAfterTap, settleAfterTap, settleAfterTouchMove, modeAfterTouchMove,\n"
        "  modeAfterSlowWheel, settleAfterSlowWheel, lastGestureAfterLocate,\n"
        "  pinnedAfterGlideNearBottom, pinnedAfterHash, modeNoOverflow, modeOnTrack,\n"
        "  modeAfterBlur, modeAfterDocPointerUp,\n"
        "}));"
    )
    assert out["observedBoard"] is True
    assert out["settleKeptByStreaming"] is True
    assert out["topAfterBoardGrowth"] >= 9000
    assert out["pinnedAfterTap"] is True
    assert out["settleAfterTap"] is True
    assert out["settleAfterTouchMove"] is False
    assert out["modeAfterTouchMove"] == "READING"
    assert out["modeAfterSlowWheel"] == "READING"
    assert out["settleAfterSlowWheel"] is False
    assert out["lastGestureAfterLocate"] == "NONE"
    assert out["pinnedAfterGlideNearBottom"] is False
    assert out["pinnedAfterHash"] is False
    assert out["modeNoOverflow"] != "DRAGGING"
    assert out["modeOnTrack"] == "DRAGGING"
    assert out["modeAfterBlur"] != "DRAGGING"
    assert out["modeAfterDocPointerUp"] != "DRAGGING"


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
        "const srText = fakeDoc.getElementById('srStatus').textContent;\n"
        "const nestedRole = feed.loadingEl?.getAttribute('role');\n"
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
        "process.stdout.write(JSON.stringify({\n"
        "  delayMs, fastFlashed, slowVisible, busyAttr, srText, nestedRole, clearedAfterDone,\n"
        "  timersAfterSwitch, loadingEvents,\n"
        "}));"
    )
    assert out["delayMs"] == 180
    assert out["fastFlashed"] is False
    assert out["slowVisible"] is True
    assert out["busyAttr"] == "true"
    assert out["srText"] == "正在加载会话…"
    assert out["nestedRole"] is None
    assert out["clearedAfterDone"] is True
    assert out["timersAfterSwitch"] == 0
    assert out["loadingEvents"] == ["ok:true", "ok:false"]


def test_history_retry_backs_off_and_terminates_after_max_attempts() -> None:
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
        "const origSet = globalThis.setTimeout;\n"
        "globalThis.clearTimeout = win.clearTimeout;\n"
        "globalThis.setTimeout = (fn, ms) => win.setTimeout(fn, ms);\n"
        "const root = new FakeEl('main');\n"
        "root.removeAttribute = (k) => { delete root.attrs[k]; delete root[k]; };\n"
        "const feed = makeFeedView(FeedView, {}, root);\n"
        "feed.doc = { ...fakeDoc, defaultView: win };\n"
        "let calls = 0;\n"
        "let succeedOnSecond = true;\n"
        "const events = [];\n"
        "const delays = [];\n"
        "const errors = [];\n"
        "const session = new ThreadSession({\n"
        "  fetchImpl: async () => {\n"
        "    calls += 1;\n"
        "    if (succeedOnSecond && calls === 2) {\n"
        "      return { ok: true, json: async () => ({ turns: [], events: [] }) };\n"
        "    }\n"
        "    return { ok: false, status: 503 };\n"
        "  },\n"
        "  eventSourceFactory: () => ({ close() {} }),\n"
        "});\n"
        "const handlers = {\n"
        "  onHistory: () => {}, onEvent: () => {}, onConnState: () => {},\n"
        "  onError: (m) => errors.push(m),\n"
        "  onLoadingChange: (active) => { events.push(active); feed.setHistoryLoading(active); },\n"
        "};\n"
        "await session.open('web:retry', handlers);\n"
        "const afterFirstFail = events.slice();\n"
        "for (const [id, t] of [...timers.entries()]) { if (t.ms < 1000) { timers.delete(id); t.fn(); } }\n"
        "const visibleBeforeRetry = Boolean(feed.loadingEl);\n"
        "const retryTimer = [...timers.values()].find((t) => t.ms >= 1000);\n"
        "timers.clear();\n"
        "retryTimer.fn();\n"
        "await new Promise((r) => origSet(r, 5));\n"
        "const visibleAfterSettle = Boolean(feed.loadingEl);\n"
        "session.close();\n"
        "succeedOnSecond = false;\n"
        "events.length = 0;\n"
        "await session.open('web:dead', handlers);\n"
        "for (let i = 0; i < 8; i++) {\n"
        "  for (const [id, t] of [...timers.entries()]) { if (t.ms < 1000) { timers.delete(id); t.fn(); } }\n"
        "  const t = [...timers.entries()].find(([, v]) => v.ms >= 1000);\n"
        "  if (!t) break;\n"
        "  timers.delete(t[0]);\n"
        "  delays.push(t[1].ms);\n"
        "  t[1].fn();\n"
        "  await new Promise((r) => origSet(r, 2));\n"
        "  for (const [id, t2] of [...timers.entries()]) { if (t2.ms < 1000) { timers.delete(id); t2.fn(); } }\n"
        "}\n"
        "const terminalLoadingVisible = Boolean(feed.loadingEl);\n"
        "const remainingRetryTimers = [...timers.values()].filter((t) => t.ms >= 1000).length;\n"
        "session.close();\n"
        "globalThis.clearTimeout = origClear;\n"
        "globalThis.setTimeout = origSet;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  afterFirstFail, visibleBeforeRetry, visibleAfterSettle, events,\n"
        "  delays, terminalLoadingVisible, remainingRetryTimers, lastError: errors[errors.length - 1] || '',\n"
        "}));"
    )
    assert out["afterFirstFail"] == [True]
    assert out["visibleBeforeRetry"] is True
    assert out["visibleAfterSettle"] is False
    assert out["events"] == [True, False]
    assert out["delays"] == [1500, 3000, 6000, 12000, 12000]
    assert out["terminalLoadingVisible"] is False
    assert out["remainingRetryTimers"] == 0
    assert "已停止自动重试" in out["lastError"]


def test_loading_css_uses_shared_token_and_single_reduced_motion_block() -> None:
    css = (REPO_ROOT / "src/nika/static/styles.css").read_text(encoding="utf-8")
    rule = css.split(".feed-loading {", 1)[1].split("}", 1)[0]
    assert "font-size: var(--text-sm);" in rule
    assert "12.5px" not in rule
    assert css.count(".feed-loading-dots i") == 3
