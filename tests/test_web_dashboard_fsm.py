"""Dashboard quiet-poll interaction contracts and exhaustive BFS check.

Drives the bundled ``dashboard.js`` / ``dashboard_charts.js`` with deterministic
virtual timers (200ms search debounce) and a DOM stub that tracks node detaches
and focus loss, checking four invariants across all reachable states:

- I1: unchanged quiet polls skip body rebuild and preserve details/scroll/focus.
- I2: changed quiet polls render fresh data and preserve details/scroll/focus.
- I3: once the debounce settles, the visible search input equals ``filters.q``.
- I4: during IME composition, a changed poll never detaches the search input.
"""

from __future__ import annotations

from tests.support import REPO_ROOT, STATIC_URI, run_web_module

_DOM_FIDELITY = f"""
import {{ DashboardController }} from '{STATIC_URI}dashboard.js';

let timers = [];
let nextTimerId = 1;
let activeDash = null;
const syncDebounceMarker = () => {{
  if (activeDash && !timers.some((t) => t.ms === 200)) {{
    activeDash._lastSearchDebounce = null;
  }}
}};
globalThis.setTimeout = (fn, ms) => {{
  const id = nextTimerId++;
  if (activeDash && ms === 200) {{
    const s = searchBox();
    const val = s ? s.value : null;
    activeDash._lastSearchDebounce = {{ value: val, connected: s ? s.isConnected : false }};
  }}
  const wrapped = ms === 200 ? (...args) => {{ try {{ fn(...args); }} finally {{ syncDebounceMarker(); }} }} : fn;
  timers.push({{ id, fn: wrapped, ms }});
  return id;
}};
globalThis.clearTimeout = (id) => {{
  timers = timers.filter((t) => t.id !== id);
  syncDebounceMarker();
}};
const fireTimers = () => {{
  const pending = [...timers];
  timers = [];
  pending.forEach((t) => t.fn());
}};

function walk(el, pred, out = []) {{
  for (const c of el.children || []) {{
    if (c.tagName) {{ if (pred(c)) out.push(c); walk(c, pred, out); }}
  }}
  return out;
}}
const proto = Object.getPrototypeOf(fakeDoc.createElement('div'));
Object.defineProperty(proto, 'isConnected', {{
  configurable: true,
  get() {{
    let cur = this;
    while (cur) {{
      if (cur === fakeDoc.body || cur.tagName === 'BODY') return true;
      if (!cur.parentNode) return Boolean(cur.id && fakeDoc.getElementById(cur.id) === cur);
      cur = cur.parentNode;
    }}
    return false;
  }},
}});
const origReplaceChildren = proto.replaceChildren;
proto.replaceChildren = function (...nodes) {{
  let cur = fakeDoc.activeElement, inside = false;
  while (cur) {{ if (cur === this) {{ inside = true; break; }} cur = cur.parentNode; }}
  for (const c of this.children || []) {{ if (c && typeof c === 'object') c.parentNode = null; }}
  origReplaceChildren.call(this, ...nodes);
  if (inside) fakeDoc.activeElement = {{ tagName: 'BODY' }};
}};
// Real browsers return a NodeList (iterable, forEach, item, length — NO .find).
function asNodeList(arr) {{
  const list = {{
    length: arr.length,
    item: (i) => arr[i] ?? null,
    forEach: (cb, thisArg) => arr.forEach(cb, thisArg),
    [Symbol.iterator]: () => arr[Symbol.iterator](),
  }};
  arr.forEach((el, i) => {{ list[i] = el; }});
  return list;
}}
const origQsa = proto.querySelectorAll;
proto.querySelectorAll = function (sel) {{
  if (sel === '.dash-hit') {{
    return asNodeList(walk(this, (e) => e.classList?.contains('dash-hit')));
  }}
  return asNodeList(Array.from(origQsa.call(this, sel)));
}};
// Mirror SVG <rect class="dash-hit" data-focus-key=...> emitted via innerHTML
// into focusable stub nodes so restoreBodyFocus runs through the real poll path.
const htmlDesc = Object.getOwnPropertyDescriptor(proto, 'innerHTML');
Object.defineProperty(proto, 'innerHTML', {{
  configurable: true,
  get() {{ return htmlDesc.get.call(this); }},
  set(v) {{
    htmlDesc.set.call(this, v);
    if (this.classList?.contains('dash-chart-wrap')) {{
      for (const m of String(v).matchAll(/data-focus-key="([^"]+)"/g)) {{
        const r = fakeDoc.createElement('rect');
        r.classList.add('dash-hit');
        r.dataset.focusKey = m[1];
        this.appendChild(r);
      }}
      const cross = fakeDoc.createElement('g');
      cross.classList.add('dash-crosshair');
      cross.setAttribute('visibility', 'hidden');
      this.appendChild(cross);
    }}
  }},
}});
fakeDoc.querySelectorAll = (sel) => proto.querySelectorAll.call(
  fakeDoc.getElementById('dashboardBody'), sel
);
const clone = (x) => JSON.parse(JSON.stringify(x));
function makeDash(srv) {{
  return new DashboardController(fakeDoc, {{
    isMobile: () => false,
    api: async (url) => {{
      if (url === '/api/im/status') return {{ ok: false, status: 503, json: async () => ({{}}) }};
      if (url === '/api/watches') return {{ ok: true, status: 200, json: async () => ({{ watches: clone(srv.watches) }}) }};
      return {{ ok: true, status: 200, json: async () => clone(srv.dashData) }};
    }},
  }});
}}
function baseServer(ver) {{
  return {{
    dashData: {{
      overview: {{ active_watches: 2, pending_decisions: 0 }},
      today: {{ date: '2026-12-12', input_tokens: 0, output_tokens: 0, est_cost_usd: 0, runs: 0 }},
      action_queue: {{ need_decision: [], recent_failures: [], active: [] }},
      abnormal_watches: [],
      usage_daily: [], specialists: [], memory: {{}},
    }},
    watches: [
      {{ watch_id: 'w1', name: 'Alpha', kind: 'watch', state: 'active',
        wake_count: ver, tokens_used: 100, cursor: {{}}, work_keys: {{}},
        standing_notes: [], next_check_at: '2030-01-01T00:00:00Z' }},
      {{ watch_id: 'w2', name: 'Beta', kind: 'watch', state: 'sleeping',
        wake_count: 3, tokens_used: 200, cursor: {{}}, work_keys: {{}},
        standing_notes: [] }},
    ],
  }};
}}
function searchBox() {{
  return walk(fakeDoc.getElementById('dashboardBody'),
    (e) => e.dataset?.focusKey === 'watch-filter:q')[0] || null;
}}
"""


def test_dashboard_search_debounce_and_ime_survive_changed_poll() -> None:
    out = run_web_module(
        _DOM_FIDELITY
        + """
const srv = baseServer(2);
const dash = makeDash(srv);
dash.open('watches');
await new Promise((r) => setImmediate(r));

// Case A: debounce pending when a changed poll arrives.
const inputA = searchBox();
inputA.focus();
inputA.value = 'Al';
inputA.listeners.input({ target: inputA });
srv.watches[0].wake_count = 99;
await dash.refresh(true);
const sameAfterChanged = searchBox() === inputA;
const valueAfterChanged = searchBox()?.value;
fireTimers();
const qAfterDebounce = dash.automationFilters.q;
const valueAfterDebounce = searchBox()?.value;
const listAfterDebounce = fakeDoc.getElementById('dashboardBody').textContent;
const clearShownWhileFiltered = !dash.clearFiltersBtn?.classList.contains('hidden');
// Clear the query via IME compositionend: clear button must hide again.
const inputClear = searchBox();
inputClear.listeners.compositionstart();
inputClear.value = '';
inputClear.listeners.compositionend();
const clearHiddenAfterEmpty = dash.clearFiltersBtn?.classList.contains('hidden');

// Case B: IME composition in progress when a changed poll arrives.
const inputB = searchBox();
inputB.listeners.compositionstart();
inputB.value = 'zhi';
inputB.listeners.input({ target: inputB });
const composingFlag = dash.filterComposing;
srv.watches[0].wake_count = 100;
await dash.refresh(true);
const sameDuringIme = searchBox() === inputB;
const imeValueKept = searchBox()?.value;
dash.close();
process.stdout.write(JSON.stringify({
  sameAfterChanged, valueAfterChanged, qAfterDebounce, valueAfterDebounce,
  alphaShown: listAfterDebounce.includes('Alpha'),
  betaHidden: !listAfterDebounce.includes('Beta'),
  clearShownWhileFiltered, clearHiddenAfterEmpty,
  composingFlag, sameDuringIme, imeValueKept,
}));
"""
    )
    assert out["sameAfterChanged"] is True, out
    assert out["valueAfterChanged"] == "Al", out
    assert out["qAfterDebounce"] == "Al", out
    assert out["valueAfterDebounce"] == "Al", out
    assert out["alphaShown"] is True and out["betaHidden"] is True, out
    assert out["clearShownWhileFiltered"] is True, out
    assert out["clearHiddenAfterEmpty"] is True, out
    assert out["composingFlag"] is True, out
    assert out["sameDuringIme"] is True, out
    assert out["imeValueKept"] == "zhi", out


def test_dashboard_overview_abnormal_banner_reads_top_level_summary() -> None:
    out = run_web_module(
        _DOM_FIDELITY
        + """
const srv = baseServer(1);
srv.dashData.today = { date: '2026-12-12', input_tokens: 0, output_tokens: 0, est_cost_usd: 0, runs: 0 };
srv.dashData.action_queue = { need_decision: [], recent_failures: [], active: [] };
srv.dashData.abnormal_watches = [
  { watch_id: 'w2', name: 'Beta', kind: 'watch', state: 'failed', consecutive_failures: 3 },
];
const dash = makeDash(srv);
dash.open('overview');
await new Promise((r) => setImmediate(r));
const body = fakeDoc.getElementById('dashboardBody');
const banner = body.querySelectorAll('.dash-abnormal-strip')[0];
const bannerText = banner ? banner.textContent : null;
const headings = Array.from(body.querySelectorAll('.dash-card-head, h3, strong'))
  .map((e) => e.textContent);
dash.close();
process.stdout.write(JSON.stringify({ bannerText, headings, bodyText: body.textContent }));
"""
    )
    assert out["bannerText"] is not None, out
    assert "1 项自动化失败或预算耗尽" in out["bannerText"], out
    assert "异常自动化 (1)" in out["bodyText"], out


def test_dashboard_chart_focus_upcoming_countdown_and_crosshair() -> None:
    charts_src = (
        REPO_ROOT / "src/nika/web/static/dashboard_charts.js"
    ).read_text(encoding="utf-8")
    assert 'class="dash-hit" data-focus-key=' in charts_src

    out = run_web_module(
        _DOM_FIDELITY
        + """
let now = new Date('2026-12-12T02:22:00Z').getTime();
Date.now = () => now;
const srv = baseServer(1);
srv.watches[0].next_check_at = '2026-12-12T02:23:00Z';
srv.dashData.overview.upcoming_wakes = [{
  watch_id: 'w1', name: 'Alpha', kind: 'watch', state: 'active',
  next_check_at: '2026-12-12T02:23:00Z', owner_thread_key: 'watch:w1',
}];
srv.dashData.usage_daily = [
  { day: '12-11', input_tokens: 100, output_tokens: 50, cached_tokens: 10, est_cost_usd: 0.01 },
  { day: '12-12', input_tokens: 200, output_tokens: 80, cached_tokens: 20, est_cost_usd: 0.02 },
];
const dash = makeDash(srv);
dash.open('overview');
await new Promise((r) => setImmediate(r));
const body = fakeDoc.getElementById('dashboardBody');
const upcomingWake = Array.from(body.querySelectorAll('[data-wake-watch]'))
  .find((e) => e.dataset.wakeWatch === 'w1');
const upcomingBefore = upcomingWake ? upcomingWake.textContent : null;
now += 70000;
await dash.refresh(true);
const upcomingAfter = Array.from(body.querySelectorAll('[data-wake-watch]'))
  .find((e) => e.dataset.wakeWatch === 'w1')?.textContent || null;

// Focus a chart hit rect, then change chart data on poll; production
// renderBody -> restoreBodyFocus must restore focus without any manual call.
const wrap = body.querySelectorAll('.dash-chart-wrap')[0];
const hit = body.querySelectorAll('.dash-hit')[1];
const hitFocusKey = hit ? hit.dataset?.focusKey : null;
if (hit) hit.focus();
srv.dashData.usage_daily[1].input_tokens = 999;
await dash.refresh(true);
const focusedAfterPoll = fakeDoc.activeElement?.dataset?.focusKey || null;
const cross = body.querySelectorAll('.dash-chart-wrap')[0]?.querySelector('.dash-crosshair');
if (cross) cross.setAttribute('visibility', 'visible');
dash.hideTooltip();
const crossAfterHide = cross ? cross.getAttribute('visibility') : null;
dash.close();
process.stdout.write(JSON.stringify({
  hasUpcomingWakeAttr: Boolean(upcomingWake),
  upcomingBefore, upcomingAfter, hitFocusKey, focusedAfterPoll, crossAfterHide,
}));
"""
    )
    assert out["hasUpcomingWakeAttr"] is True, out
    assert out["upcomingBefore"] is not None and "1 分钟" in out["upcomingBefore"], out
    assert out["upcomingAfter"] is not None and "刚刚到点" in out["upcomingAfter"], out
    assert out["hitFocusKey"] is not None, out
    assert out["focusedAfterPoll"] == out["hitFocusKey"], out
    assert out["crossAfterHide"] == "hidden", out


def test_dashboard_polling_fsm_bfs_invariants() -> None:
    out = run_web_module(
        _DOM_FIDELITY
        + """
function restore(L) {
  if (activeDash) activeDash._lastSearchDebounce = null;
  timers = [];
  const srv = baseServer(L.serverVer);
  const dash = makeDash(srv);
  activeDash = dash;
  dash.tab = L.tab;
  dash.data = clone(L.data);
  dash.watches = clone(L.watches);
  dash.automationFilters = clone(L.filters);
  dash.watchFilter = L.watchFilter;
  dash.renderChrome();
  dash.renderBody({ quiet: true });
  dash.lastDataSig = L.lastDataSig;
  dash.lastRenderedView = L.lastRenderedView;
  dash._lastWatchesSig = L.lastWatchesSig;
  dash._lastViewKey = L.lastViewKey;
  const body = fakeDoc.getElementById('dashboardBody');
  const det = body.querySelectorAll('details')[0];
  if (det) det.open = L.detailsOpen;
  body.scrollTop = L.scrollTop;
  if (L.tab === 'watches') {
    const search = searchBox();
    if (search) {
      search.value = L.searchDomValue;
      if (L.composing) {
        search.listeners.compositionstart();
      }
      if (L.pendingDebounceValue !== null) {
        search.value = L.pendingDebounceValue;
        search.listeners.input({ target: search });
        if (!L.pendingDebounceConnected) {
          const host = fakeDoc.getElementById('dashboardBody');
          for (const c of host.children || []) { c.parentNode = null; }
        }
      }
    }
  } else if (L.pendingDebounceValue !== null || L.composing) {
    const detachedHost = fakeDoc.createElement('div');
    dash.renderWatchesTab(detachedHost);
    const staleSearch = walk(detachedHost, (e) => e.dataset?.focusKey === 'watch-filter:q')[0];
    if (staleSearch) {
      if (L.composing) staleSearch.listeners.compositionstart();
      if (L.pendingDebounceValue !== null) {
        staleSearch.value = L.pendingDebounceValue;
        staleSearch.listeners.input({ target: staleSearch });
      }
    }
    dash.watchListEl = null;
  }
  if (L.focusKey === 'tab:1') {
    fakeDoc.getElementById('dashTabs').children[1]?.focus();
  } else if (L.focusKey) {
    body.querySelectorAll(`[data-focus-key="${L.focusKey}"]`)[0]?.focus();
  } else {
    fakeDoc.activeElement = null;
  }
  return { dash, srv, body, searchNode: searchBox() };
}

function extract(st) {
  const { dash, body } = st;
  const search = searchBox();
  const act = fakeDoc.activeElement;
  let focusKey = null;
  if (act?.dataset?.focusKey) focusKey = act.dataset.focusKey;
  else if (act && fakeDoc.getElementById('dashTabs').children.includes(act)) focusKey = 'tab:1';
  return {
    tab: dash.tab,
    serverVer: st.srv.watches[0].wake_count,
    data: dash.data,
    watches: dash.watches,
    filters: dash.automationFilters,
    watchFilter: dash.watchFilter,
    lastDataSig: dash.lastDataSig,
    lastRenderedView: dash.lastRenderedView,
    lastWatchesSig: dash._lastWatchesSig,
    lastViewKey: dash._lastViewKey,
    detailsOpen: Boolean(body.querySelectorAll('details')[0]?.open),
    scrollTop: body.scrollTop,
    searchDomValue: search ? search.value : '',
    pendingDebounceValue: dash.filterSearchTimer != null ? (dash._lastSearchDebounce?.value ?? null) : null,
    pendingDebounceConnected: dash.filterSearchTimer != null ? (dash._lastSearchDebounce?.connected ?? null) : null,
    composing: Boolean(dash.filterComposing),
    focusKey,
    clearHidden: dash.clearFiltersBtn ? dash.clearFiltersBtn.classList.contains('hidden') : null,
    renderedWake99: body.textContent.includes('99 次'),
  };
}

function keyOf(L) {
  return JSON.stringify([
    L.tab, L.lastRenderedView, L.lastDataSig, L.lastWatchesSig, L.lastViewKey, L.serverVer, L.watches,
    L.filters, L.searchDomValue, L.pendingDebounceValue, L.pendingDebounceConnected, L.composing,
    L.detailsOpen, L.scrollTop, L.focusKey, L.clearHidden,
  ]);
}

const violations = {};
const traces = {};
let i35Checks = 0;
let i1WatchChecks = 0;
function record(id, trace, detail) {
  if (!(id in violations)) {
    violations[id] = detail;
    traces[id] = trace.join(' -> ');
  }
}
function check(prev, next, action, searchSurvived, trace) {
  if (action === 'poll_unchanged') {
    if (next.tab === 'watches' && prev._watchFirstCard) {
      i1WatchChecks++;
      if (prev._watchFirstCard !== next._watchFirstCard) record('I1_QUIET_REBUILT_DOM', trace, 'poll_unchanged rebuilt watch list');
    }
    if (prev.detailsOpen !== next.detailsOpen || prev.scrollTop !== next.scrollTop || prev.focusKey !== next.focusKey) {
      record('I1_QUIET_LOST_UI_STATE', trace, 'lost details/scroll/focus on unchanged poll');
    }
  }
  if (action === 'poll_changed' && next.serverVer === 99 && next.tab === 'watches') {
    const f = next.filters;
    const alphaFilteredOut = next.tab === 'watches' && (
      (f.q && !'alpha'.includes(f.q.toLowerCase())) ||
      f.kind === 'schedule' ||
      ['paused', 'failed', 'done', 'sleeping', 'need_decision'].includes(f.status) ||
      f.target === 'feishu_dm' ||
      Boolean(f.group)
    );
    if (!alphaFilteredOut && !next.renderedWake99) record('I2_STALE_AFTER_CHANGE', trace, 'wake_count=99 not rendered');
    if (next.watches[0].wake_count !== 99) record('I2_MODEL_NOT_UPDATED', trace, 'watches state not updated');
    if (prev.detailsOpen !== next.detailsOpen || prev.scrollTop !== next.scrollTop) {
      record('I2_CHANGED_LOST_DETAILS_OR_SCROLL', trace, 'details/scroll lost');
    }
    if (prev.focusKey !== next.focusKey) record('I2_CHANGED_LOST_FOCUS', trace, 'focus lost');
  }
  if (next.tab === 'watches' && (next.pendingDebounceValue === null || !next.pendingDebounceConnected) && !next.composing) {
    i35Checks++;
    if (next.searchDomValue !== next.filters.q) {
      record('I3_SEARCH_DIVERGES_FROM_FILTER', trace, `input=${JSON.stringify(next.searchDomValue)} vs q=${JSON.stringify(next.filters.q)}`);
    }
    const f = next.filters;
    const expectHidden = !(f.kind !== 'all' || f.status !== 'active' || f.target !== 'all' || f.group || f.q);
    if (next.clearHidden !== null && next.clearHidden !== expectHidden) {
      record('I5_FILTER_CHROME_STALE', trace, `clearHidden=${next.clearHidden} expected=${expectHidden}`);
    }
  }
  if (action === 'poll_changed' && prev.tab === 'watches' && prev.composing && !searchSurvived) {
    record('I4_IME_INPUT_DETACHED', trace, 'search input replaced during IME composition');
  }
}

const initSrv = baseServer(2);
const baseDash = makeDash(initSrv);
activeDash = baseDash;
baseDash.tab = 'watches';
baseDash.data = clone(initSrv.dashData);
baseDash.watches = clone(initSrv.watches);
baseDash.renderChrome();
baseDash.renderBody();
baseDash.lastDataSig = JSON.stringify([initSrv.dashData, initSrv.watches, null]);
baseDash._lastWatchesSig = JSON.stringify([baseDash.watches, null]);
baseDash._lastViewKey = baseDash.viewKey();
const initL = extract({ dash: baseDash, srv: initSrv, body: fakeDoc.getElementById('dashboardBody') });

const seen = new Set();
const queue = [{ L: initL, trace: [] }];
let states = 0, edges = 0;
const MAX_DEPTH = 5;
while (queue.length) {
  const { L, trace } = queue.shift();
  const k = keyOf(L);
  if (seen.has(k)) continue;
  seen.add(k);
  states++;
  if (trace.length >= MAX_DEPTH) continue;
  const step = async (label, fn) => {
    const st = restore(L);
    const firstBefore = st.body.children[0];
    const watchFirstBefore = st.dash.tab === 'watches' ? st.dash.watchListEl?.children?.[0] || null : null;
    const searchBefore = st.searchNode;
    await fn(st);
    const next = extract(st);
    next._firstChild = st.body.children[0];
    next._watchFirstCard = st.dash.tab === 'watches' ? st.dash.watchListEl?.children?.[0] || null : null;
    L._firstChild = firstBefore;
    L._watchFirstCard = watchFirstBefore;
    check(L, next, label, searchBox() === searchBefore, [...trace, label]);
    edges++;
    queue.push({ L: next, trace: [...trace, label] });
  };
  await step('poll_unchanged', async (st) => {
    // Align server to the client's last-seen state so 'poll_unchanged' cannot
    // pick up an earlier server mutation that an overview-tab poll skipped.
    st.srv.watches = clone(st.dash.watches);
    await st.dash.refresh(true);
  });
  if (L.serverVer !== 99) {
    await step('poll_changed', async (st) => { st.srv.watches[0].wake_count = 99; await st.dash.refresh(true); });
  }
  await step('toggle_details', async (st) => {
    const d = st.body.querySelectorAll('details')[0];
    if (d) d.open = !d.open;
  });
  await step('scroll', async (st) => { st.body.scrollTop = st.body.scrollTop ? 0 : 240; });
  await step('focus_tab', async () => { fakeDoc.getElementById('dashTabs').children[1]?.focus(); });
  await step('switch_tab', async (st) => {
    st.dash.switchTab(st.dash.tab === 'watches' ? 'overview' : 'watches');
  });
  if (L.tab === 'watches') {
    await step('focus_select_w1', async (st) => {
      st.body.querySelectorAll('[data-focus-key="watch-target:w1"]')[0]?.focus();
    });
    await step('type_search_Al', async () => {
      const s = searchBox();
      s.focus();
      s.value = 'Al';
      s.listeners.input({ target: s });
    });
    if (!L.composing) {
      await step('ime_start', async () => {
        const s = searchBox();
        s.focus();
        s.listeners.compositionstart();
        s.value = 'zh';
        s.listeners.input({ target: s });
      });
    } else {
      await step('ime_end', async () => {
        searchBox().listeners.compositionend();
      });
    }
    await step('click_kind_seg', async (st) => {
      st.dash.filterKindBtns[st.dash.automationFilters.kind === 'schedule' ? 'all' : 'schedule'].onclick();
    });
    await step('click_clear_filters', async (st) => {
      st.dash.clearFiltersBtn.onclick();
    });
    for (const [key, val, alt] of [['status', 'paused', 'active'], ['target', 'web', 'all'], ['group', 'ungrouped', '']]) {
      await step(`change_${key}_select`, async () => {
        const sel = walk(fakeDoc.getElementById('dashboardBody'), (e) => e.dataset?.filterKey === key)[0];
        sel.value = sel.value === val ? alt : val;
        sel.onchange();
      });
    }
  }
  if (L.composing) {
    await step('ime_switch_away_back', async (st) => {
      st.dash.switchTab('overview');
      st.dash.switchTab('watches');
    });
  }
  if (L.pendingDebounceValue !== null) {
    await step('debounce_fire', async () => { fireTimers(); });
  }
}
process.stdout.write(JSON.stringify({ states, edges, violations, traces, i35Checks, i1WatchChecks }));
"""
    )
    assert out["violations"] == {}, out
    assert out["states"] >= 100, out
    assert out.get("i35Checks", 1) > 0, out
    assert out.get("i1WatchChecks", 0) > 0, out


def test_dashboard_debounce_and_ime_reset_on_clear_kind_tab_and_close() -> None:
    out = run_web_module(
        _DOM_FIDELITY
        + """
const srv = baseServer(2);
const dash = makeDash(srv);
dash.open('watches');
await new Promise((r) => setImmediate(r));

// 1. Type then click clear filters before 200ms debounce fires.
let s = searchBox();
s.focus();
s.value = 'Al';
s.listeners.input({ target: s });
dash.clearFiltersBtn.onclick();
fireTimers();
const qAfterClear = dash.automationFilters.q;
const domAfterClear = searchBox()?.value;

// 2. Type then click a type segment button.
s = searchBox();
s.focus();
s.value = 'Be';
s.listeners.input({ target: s });
dash.filterKindBtns.schedule.onclick();
fireTimers();
const qAfterKind = dash.automationFilters.q;
const kindAfterKind = dash.automationFilters.kind;

// 3. Type then switch tab away and back.
s = searchBox();
s.focus();
s.value = 'Zz';
s.listeners.input({ target: s });
dash.switchTab('overview');
fireTimers();
const qAfterSwitch = dash.automationFilters.q;

// 4. IME composition interrupted by tab switch must not wedge filterComposing.
dash.switchTab('watches');
s = searchBox();
s.focus();
s.listeners.compositionstart();
s.value = 'zh';
s.listeners.input({ target: s });
dash.switchTab('overview');
dash.switchTab('watches');
s = searchBox();
s.focus();
s.value = 'Al';
s.listeners.input({ target: s });
fireTimers();
const qAfterImeInterrupted = dash.automationFilters.q;
const composingAfter = dash.filterComposing;

// 5. Select onchange must sync lastRenderedView + chrome so next quiet poll
//    does not take the full-rebuild path.
const body = fakeDoc.getElementById('dashboardBody');
const statusSel = walk(body, (e) => e.dataset?.filterKey === 'status')[0];
statusSel.value = 'running';
statusSel.onchange();
const sigSyncedAfterSelect = dash.lastRenderedView === dash.viewKey();
const firstBefore = body.children[0];
await dash.refresh(true);
const skippedFullRebuild = body.children[0] === firstBefore;
dash.close();
process.stdout.write(JSON.stringify({
  qAfterClear, domAfterClear, qAfterKind, kindAfterKind, qAfterSwitch,
  qAfterImeInterrupted, composingAfter, sigSyncedAfterSelect, skippedFullRebuild,
}));
"""
    )
    assert out["qAfterClear"] == "", out
    assert out["domAfterClear"] == "", out
    assert out["qAfterKind"] == "", out
    assert out["kindAfterKind"] == "schedule", out
    assert out["qAfterSwitch"] == "", out
    assert out["qAfterImeInterrupted"] == "Al", out
    assert out["composingAfter"] is False, out
    assert out["sigSyncedAfterSelect"] is True, out
    assert out["skippedFullRebuild"] is True, out
