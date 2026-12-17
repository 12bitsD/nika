import {
  USAGE_METRICS,
  escHtml,
  formatCompactTokens,
  formatMetricValue,
  formatUsd,
  renderCommitGraph,
  renderCompactionDailyChart,
  renderCompletionRing,
  renderSparkline,
  renderSpecialistAvatar,
  renderSpecialistDonut,
  renderStackedUsageChart,
  renderUsageTrendChart,
  renderWatchStateIcon,
  stackedBreakdown,
} from './dashboard_charts.js';
import { ImSettingsController } from './im_settings.js';
import { hydrateMathElements } from './math_render.js';
import { createDomPurifySanitizer } from './sanitize.js';
import { createMarkdownRenderer } from './markdown.js';

const TABS = [
  { id: 'overview', label: '总览' },
  { id: 'watches', label: '自动化' },
  { id: 'specialists', label: '用量与成本' },
  { id: 'compactions', label: '上下文压缩' },
  { id: 'memory', label: '记忆' },
];

const MEMORY_VIEWS = [
  { id: 'library', label: '当前记忆库' },
  { id: 'runs', label: 'Dreaming 记录' },
  { id: 'conflicts', label: '拦截与冲突' },
];

const RANGE_DAYS = [1, 7, 14, 30];
const TZ_OFFSET_MIN = 480;
const L0_BUDGET_BYTES = 6144;
const BUDGET_SAVE_ERRORS = {
  400: '预算金额不合法（需为 ≥ 0 且 ≤ 100000 的数字）',
  401: '登录状态已失效，请重新登录',
  403: '没有权限修改每日预算',
  413: '请求内容过大',
  503: '配置文件暂时不可写，请稍后重试',
};
const BUDGET_SAVE_FALLBACK_ERROR = '保存每日预算失败，请稍后重试';

const SPEC_META = {
  main: { role: '主助理 · 调度', tone: 'accent' },
  coder: { role: '编码 · 修复', tone: 'accent-2' },
  top_talent: { role: '架构 · 挑刺', tone: 'ok' },
  doc_research: { role: '资料 · 调研', tone: 'warn' },
  eval: { role: '评测 · 验真', tone: 'err' },
  wish: { role: '审计 · 愿望清单', tone: 'warn' },
  dreaming: { role: '记忆整理 · 提炼', tone: 'ok' },
};

function formatDuration(sec) {
  const n = Math.max(0, Number(sec) || 0);
  if (n < 60) {
    return `${Math.round(n)} 秒`;
  }
  if (n < 3600) {
    return `${Math.round(n / 60)} 分钟`;
  }
  return `${(n / 3600).toFixed(1)} 小时`;
}

function beijingDateRange(days = 14) {
  const d = RANGE_DAYS.includes(Number(days)) ? Number(days) : 14;
  const bjNow = new Date(Date.now() + TZ_OFFSET_MIN * 60000);
  const end = bjNow.toISOString().slice(0, 10);
  const startDate = new Date(bjNow.getTime() - (d - 1) * 86400000);
  return { start: startDate.toISOString().slice(0, 10), end };
}

const STATE_LABELS = {
  running: '运行中',
  queued: '排队中',
  blocked: '受阻挂起',
  failed: '失败',
  done: '已完成',
  interrupted: '已中断',
  active: '运行中',
  sleeping: '定时休眠',
  waiting_event: '等待事件',
  need_decision: '待拍板',
  done: '已完成',
  paused: '已暂停',
  failed: '已失败',
  planning: '计划中',
};

const TASK_STATUS_LABELS = {
  running: '运行中',
  queued: '排队中',
  done: '已完成',
  failed: '失败',
  need_decision: '待拍板',
  blocked: '受阻',
  interrupted: '已中断',
};

const MEMORY_SANITIZE_CFG = Object.freeze({
  ALLOWED_TAGS: [
    'a', 'b', 'blockquote', 'br', 'code', 'del', 'div', 'em', 'h1', 'h2',
    'h3', 'h4', 'h5', 'h6', 'hr', 'i', 'kbd', 'li', 'ol', 'p', 'pre',
    's', 'small', 'span', 'strong', 'sub', 'sup', 'table', 'tbody', 'td',
    'th', 'thead', 'tr', 'ul',
  ],
  ALLOWED_ATTR: ['href', 'title', 'class', 'target', 'rel'],
  FORBID_TAGS: [
    'button', 'input', 'details', 'summary', 'img', 'style', 'iframe',
    'form', 'script', 'object', 'embed', 'svg', 'math',
  ],
  FORBID_ATTR: ['onclick', 'onerror', 'onload', 'srcset', 'formaction'],
});

export function watchStateLabel(state) {
  return STATE_LABELS[state] || state || '未知';
}

function cleanTaskTitle(raw) {
  return String(raw || '').replace(/`/g, '').replace(/\s+/g, ' ').trim();
}

function formatTaskTime(iso) {
  if (!iso) {
    return '';
  }
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) {
    return '';
  }
  const hm = d.toLocaleTimeString('zh-CN', {
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  });
  const now = new Date();
  const sameDay = d.getFullYear() === now.getFullYear()
    && d.getMonth() === now.getMonth()
    && d.getDate() === now.getDate();
  return sameDay ? hm : `${d.getMonth() + 1}/${d.getDate()} ${hm}`;
}

export function formatNextWake(iso) {
  if (!iso) {
    return '无定时（事件触发）';
  }
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) {
    return '';
  }
  const diff = d.getTime() - Date.now();
  const absMin = Math.round(Math.abs(diff) / 60000);
  const hm = d.toLocaleTimeString('zh-CN', {
    hour: '2-digit', minute: '2-digit', hour12: false,
  });
  if (absMin < 1) {
    return diff >= 0 ? '即将唤醒' : '刚刚到点';
  }
  if (absMin < 60) {
    return diff >= 0 ? `${absMin} 分钟后 (${hm})` : `${absMin} 分钟前到点`;
  }
  const md = `${d.getMonth() + 1}/${d.getDate()} ${hm}`;
  return diff >= 0 ? `下次 ${md}` : `到点 ${md}`;
}

function describeScheduleCadence(w) {
  if (!w || w.kind !== 'schedule') {
    return '';
  }
  if (w.schedule_kind === 'once') {
    return '单次定时';
  }
  if (w.cron_expr) {
    const parts = String(w.cron_expr).trim().split(/\s+/);
    if (
      parts.length === 5 &&
      parts[2] === '*' &&
      parts[3] === '*' &&
      parts[4] === '*' &&
      /^\d+$/.test(parts[0]) &&
      /^\d+$/.test(parts[1])
    ) {
      const utcHm = `${String(parts[1]).padStart(2, '0')}:${String(parts[0]).padStart(2, '0')}`;
      const localHm = new Date(`2026-01-01T${utcHm}:00Z`).toLocaleTimeString(
        'zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false },
      );
      return `每天 ${localHm} · cron ${w.cron_expr}`;
    }
    return `周期 cron ${w.cron_expr}`;
  }
  return '定时提醒';
}

function effectiveWatchStatus(w) {
  const live = String(w?.live_status || w?.state || '');
  const last = Array.isArray(w?.recent_runs) ? w.recent_runs[0] : null;
  if (live === 'need_decision' && last?.status === 'blocked') {
    return 'blocked';
  }
  if (live === 'done' && last?.status === 'failed') {
    return 'failed';
  }
  return live || 'sleeping';
}

function sanitizeMemoryHtml(rawHtml) {
  const purify = createDomPurifySanitizer();
  if (!purify) {
    const tmp = String(rawHtml || '')
      .replace(/<[^>]*>/g, '')
      .replace(/</g, '&lt;');
    return `<p>${tmp}</p>`;
  }
  return purify(String(rawHtml || ''), MEMORY_SANITIZE_CFG);
}

function watchTargetValue(w) {
  return String(w?.target_source || '').startsWith('feishu')
    ? 'feishu_dm'
    : 'web';
}

function isWithin(node, ancestor) {
  let cur = node;
  while (cur) {
    if (cur === ancestor) return true;
    cur = cur.parentNode || null;
  }
  return false;
}

export class DashboardController {
  constructor(doc, hooks = {}) {
    this.doc = doc;
    this.hooks = hooks;
    this.tab = 'overview';
    this.days = 14;
    this.compactions = null;
    this.compactionCases = [];
    this.compactionCli = '';
    this.compactionsLoadedDays = 0;
    this.compactionsLoading = false;
    this.compactionsLoadingDays = 0;
    this.compactionsPendingReload = false;
    this.compactionDetailCache = new Map();
    this.archiveDraftKey = '';
    this.automationFilters = this._loadAutomationFilters();
    this.filterSearchTimer = null;
    this.filterComposing = false;
    this.refreshSeq = 0;
    this._clock = 0;
    this.memoryLoaded = false;
    this.memoryLoading = false;
    this.targetSeqById = new Map();
    this.targetOverrides = new Map();
    this.targetPatchSeqById = new Map();
    this.memorySel = { kind: 'global', key: '' };
    this.data = null;
    this.summary = null;
    this.summaryEtag = '';
    this.budgetEdit = null;
    this.watches = [];
    this.memoryView = 'library';
    this.dreaming = null;
    this.dreamingLoading = false;
    this.dreamingDiffs = new Map();
    this.usageData = null;
    this.usageTasks = null;
    this.usageLoading = false;
    this._usageSeq = 0;
    this._usagePending = false;
    this._lastWatchesSig = '';
    this._lastViewKey = '';
    this.detailState = new Map();
    this.usageMetric = 'cost';
    this.usageStackBy = 'model';
    this.usageSort = 'cost';
    this.usageFilters = {
      models: [],
      specialists: [],
      workspaces: [],
      purposes: [],
      status: 'all',
      day: '',
    };
    this.traceTask = null;
    this.traceData = null;
    this.traceLoading = false;
    this.timer = null;
    this.opened = false;
    this.returnFocus = null;
    this.abortCtrl = null;
    this.imExpanded = false;
    this.imStatus = null;
    this.targetPending = new Set();
    this.notifyCardEl = null;
    this.notifySummaryEl = null;
    this.notifyCountsEl = null;
    this.notifyDotEl = null;
    this.notifyToggleBtn = null;
    this.notifyBodyEl = null;
    this.imMounted = false;
    this.imSettings = new ImSettingsController(doc, {
      api: (...args) => this.hooks.api?.(...args),
      notify: (msg) => this.hooks.notify?.(msg),
      onStatus: (summary) => {
        this.imStatus = summary;
        this.syncNotifySummary();
      },
    });
    this.mdRenderer = createMarkdownRenderer({
      sanitize: (html) => sanitizeMemoryHtml(html),
    });
    this.controlPending = new Set();
    this.watchErrors = new Map();
    this.tabBtnsByBox = new WeakMap();
    this.chromeWired = new WeakSet();
    this.lastDataSig = '';
    this.lastRenderedView = '';
    this.trendChartEl = null;
    this.trendChartSig = '';
  }

  el(tag, cls, text) {
    const node = this.doc.createElement(tag);
    if (cls) {
      node.className = cls;
    }
    if (text !== undefined) {
      node.textContent = text;
    }
    return node;
  }

  overlay() {
    return this.doc.getElementById('dashboardOverlay');
  }

  isOpen() {
    return this.opened;
  }

  open(tab = 'overview') {
    if (TABS.some((t) => t.id === tab)) {
      this.tab = tab;
    }
    this.returnFocus = this.doc.activeElement || null;
    this.opened = true;
    if (this.hooks.isMobile?.()) {
      this.hooks.setMobilePage?.('dashboard');
    } else {
      this.overlay()?.classList.remove('hidden');
      this.syncInert(true);
    }
    this.renderChrome();
    void this.refresh();
    if (this.timer === null) {
      this.timer = setInterval(() => {
        if (this.opened && this.doc.visibilityState !== 'hidden') {
          void this.refresh(true);
        }
      }, 30000);
    }
    const activeTab = (this.doc.querySelectorAll?.(
      `${this.isMobileView() ? '#mobileDashboard' : '#dashboardOverlay'} .dash-tab.active`,
    ) || [])[0];
    activeTab?.focus?.();
  }

  close(fromMobileBack = false) {
    if (!this.opened) {
      return;
    }
    this.opened = false;
    this._cancelFilterInput();
    if (this.timer !== null) {
      clearInterval(this.timer);
      this.timer = null;
    }
    this.hideTooltip();
    if (this.abortCtrl) {
      this.abortCtrl.abort();
      this.abortCtrl = null;
    }
    this.overlay()?.classList.add('hidden');
    if (this.hooks.isMobile?.()) {
      this.hooks.setMobilePage?.(fromMobileBack ? 'sessions' : 'chat');
    }
    this.syncInert(false);
    const prev = this.returnFocus;
    this.returnFocus = null;
    if (prev && typeof prev.focus === 'function') {
      prev.focus();
    }
    this.hooks.onClose?.();
  }

  syncInert(open) {
    const appEl = this.doc.getElementById('appView');
    if (appEl) {
      appEl.inert = Boolean(open) || Boolean(this.hooks.isPaletteOpen?.());
    }
  }

  isMobileView() {
    return Boolean(this.hooks.isMobile?.());
  }

  bodyEl() {
    return this.doc.getElementById(
      this.isMobileView() ? 'mDashboardBody' : 'dashboardBody',
    );
  }

  handleKey(ev) {
    if (!this.opened || this.isMobileView()) {
      return;
    }
    if (ev.key === 'Escape') {
      if (ev.isComposing || ev.keyCode === 229) {
        return;
      }
      ev.preventDefault();
      ev.stopPropagation();
      this.close();
      return;
    }
    if (ev.key !== 'Tab') {
      return;
    }
    const sheet = this.doc.getElementById('dashboardSheet');
    if (!sheet) {
      return;
    }
    const focusables = Array.from(
      sheet.querySelectorAll('button, [href], input, select, [tabindex]'),
    ).filter((n) => !n.disabled && n.tabIndex !== -1);
    if (!focusables.length) {
      return;
    }
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    const cur = this.doc.activeElement;
    if (ev.shiftKey && (cur === first || !focusables.includes(cur))) {
      ev.preventDefault();
      last.focus();
    } else if (!ev.shiftKey && (cur === last || !focusables.includes(cur))) {
      ev.preventDefault();
      first.focus();
    }
  }

  _loadAutomationFilters() {
    const base = { kind: 'all', status: 'active', target: 'all', group: '', q: '' };
    try {
      const storage = this.doc.defaultView?.localStorage || globalThis.localStorage;
      const saved = storage ? JSON.parse(storage.getItem('nika.dashboard.filters.v1') || 'null') : null;
      if (saved && typeof saved === 'object') {
        return { ...base, ...saved, q: '' };
      }
    } catch {
      // Ignore unavailable storage.
    }
    return base;
  }

  _saveAutomationFilters() {
    try {
      const storage = this.doc.defaultView?.localStorage || globalThis.localStorage;
      const { q: _q, ...persisted } = this.automationFilters;
      storage?.setItem('nika.dashboard.filters.v1', JSON.stringify(persisted));
    } catch {
      // Ignore unavailable storage.
    }
  }

  _applyWatchPayload(watchPayload, reqSeq) {
    this.watches = (watchPayload?.watches || []).map((w) => {
      const pending = this.targetOverrides.get(w.watch_id);
      if (!pending) {
        return w;
      }
      const patchSeq = this.targetPatchSeqById.get(w.watch_id) || 0;
      if (w.target_source === pending || reqSeq >= patchSeq) {
        this.targetOverrides.delete(w.watch_id);
        return w;
      }
      return { ...w, target_source: pending };
    });
    this.syncNotifySummary();
  }

  async fetchSummary(reqOpt = {}) {
    const headers = { ...(reqOpt.headers || {}) };
    if (this.summaryEtag) {
      headers['If-None-Match'] = this.summaryEtag;
    }
    const res = await this.hooks.api(
      `/api/dashboard/summary?tz_offset_min=${TZ_OFFSET_MIN}`,
      { ...reqOpt, headers },
    );
    if (!res || res.status === 304) {
      return false;
    }
    if (!res.ok) {
      return false;
    }
    const etag = res.headers?.get?.('etag');
    const payload = await res.json().catch(() => null);
    if (!payload || (!payload.today && !payload.action_queue)) {
      return false;
    }
    if (this.summaryEtag && etag && etag === this.summaryEtag) {
      return false;
    }
    if (etag) {
      this.summaryEtag = etag;
    }
    this.summary = payload;
    return true;
  }

  async refresh(quiet = false) {
    const seq = ++this.refreshSeq;
    const reqSeq = ++this._clock;
    if (!quiet) {
      this.renderLoading();
    }
    if (this.abortCtrl) {
      this.abortCtrl.abort();
    }
    const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
    this.abortCtrl = ctrl;
    const reqOpt = ctrl ? { signal: ctrl.signal } : {};
    try {
      if (quiet && this.data) {
        if (this.tab === 'memory') {
          return;
        }
        if (this.tab === 'specialists') {
          await this.loadUsageData({ quiet: true });
          return;
        }
        if (this.tab === 'overview') {
          const changed = await this.fetchSummary(reqOpt);
          if (seq !== this.refreshSeq || (ctrl && this.abortCtrl !== ctrl)) {
            return;
          }
          if (changed || this.lastError) {
            this.lastError = '';
            if (Array.isArray(this.summary?.watches)) {
              this._applyWatchPayload({ watches: this.summary.watches }, reqSeq);
            }
            if (Array.isArray(this.summary?.usage_daily)) {
              this.data = { ...this.data, usage_daily: this.summary.usage_daily };
            }
            this.renderBody({ quiet: true });
          } else {
            this.refreshRelativeTimes();
          }
          return;
        }
        const [watchRes, imRes] = await Promise.all([
          this.hooks.api('/api/watches', reqOpt),
          this.hooks.api('/api/im/status', reqOpt).catch(() => null),
        ]);
        if (!watchRes.ok) {
          return;
        }
        const [watchPayload, imPayload] = await Promise.all([
          watchRes.json(),
          imRes && imRes.ok ? imRes.json().catch(() => null) : null,
        ]);
        if (seq !== this.refreshSeq || (ctrl && this.abortCtrl !== ctrl)) {
          return;
        }
        this._applyWatchPayload(watchPayload, reqSeq);
        if (imPayload?.ok) {
          this.imSettings.applyPayload(imPayload, { quiet: true });
        }
        const dataSig = JSON.stringify([this.watches, this.imStatus || null]);
        const vKey = this.viewKey();
        const body = this.bodyEl();
        const skipRender =
          !this.lastError &&
          dataSig === this._lastWatchesSig &&
          vKey === this._lastViewKey &&
          Boolean(body?.children?.length);
        this.lastError = '';
        this._lastWatchesSig = dataSig;
        this._lastViewKey = vKey;
        if (!skipRender) {
          this.renderBody({ quiet: true });
        } else {
          this.refreshRelativeTimes();
        }
        return;
      }
      const [dashRes, watchRes, imRes, sumChanged] = await Promise.all([
        this.hooks.api(
          `/api/dashboard?days=${Math.max(7, this.days)}&include_memory=0`,
          reqOpt,
        ),
        this.hooks.api('/api/watches', reqOpt),
        this.hooks.api('/api/im/status', reqOpt).catch(() => null),
        this.fetchSummary(reqOpt).catch(() => false),
      ]);
      if (!dashRes.ok || !watchRes.ok) {
        throw new Error(`HTTP ${dashRes.status}/${watchRes.status}`);
      }
      const [dash, watchPayload, imPayload] = await Promise.all([
        dashRes.json(),
        watchRes.json(),
        imRes && imRes.ok ? imRes.json().catch(() => null) : null,
      ]);
      if (seq !== this.refreshSeq || (ctrl && this.abortCtrl !== ctrl)) {
        return;
      }
      const prevMemory = this.data?.memory;
      this.data = dash || {};
      if (!this.data.memory && prevMemory) {
        this.data.memory = prevMemory;
      }
      this._applyWatchPayload(watchPayload, reqSeq);
      if (imPayload?.ok) {
        this.imSettings.applyPayload(imPayload, { quiet: true });
      } else if (imRes && imPayload?.error === 'im_settings_unavailable') {
        this.imStatus = {
          enabled: false,
          connected: false,
          home: '',
          unavailable: true,
        };
      }
      this.lastError = '';
      const dataSig = JSON.stringify([dash, this.watches, this.imStatus || null]);
      const body = this.bodyEl();
      const skipRender =
        quiet &&
        dataSig === this.lastDataSig &&
        this.lastRenderedView === this.viewKey() &&
        Boolean(body?.children?.length);
      this.lastDataSig = dataSig;
      if (!skipRender) {
        this.renderChrome();
        this.renderBody({ quiet });
      } else {
        this.refreshRelativeTimes();
      }
      this._lastWatchesSig = JSON.stringify([this.watches, this.imStatus || null]);
      this._lastViewKey = this.viewKey();
      void sumChanged;
      if (this.tab === 'specialists') {
        void this.loadUsageData();
      } else if (this.tab === 'overview' && !this.dreaming) {
        void this.ensureDreamingLoaded({ quiet: true });
      } else if (
        this.tab === 'compactions' &&
        this.compactions &&
        this.compactionsLoadedDays === this.days
      ) {
        void this.ensureCompactionsLoaded({ force: true });
      }
    } catch (err) {
      if (err?.name === 'AbortError' || seq !== this.refreshSeq || quiet) {
        return;
      }
      this.lastError = String(err?.message || err);
      const body = this.bodyEl();
      if (body) {
        this.lastDataSig = '';
        this.lastRenderedView = '';
        body.replaceChildren(
          this.el('div', 'dash-empty', '看板数据加载失败，请稍后点击刷新重试。'),
        );
      }
    }
  }

  viewKey() {
    const f = this.automationFilters || {};
    return [
      this.isMobileView() ? 'm' : 'd',
      this.tab,
      this.days,
      this.watchFilter || '',
      f.kind || '',
      f.status || '',
      f.target || '',
      f.group || '',
      this.memorySel.kind,
      this.memorySel.key,
    ].join(':');
  }

  wakeLabelFor(w) {
    return w.state === 'paused'
      ? '已暂停，不会自动唤醒'
      : formatNextWake(w.display_next_at || w.next_check_at);
  }

  refreshRelativeTimes() {
    const body = this.bodyEl();
    if (!body || (this.tab !== 'watches' && this.tab !== 'overview')) {
      return;
    }
    const byId = new Map(
      this.watches.map((w) => [String(w.watch_id || ''), w]),
    );
    const pool = body.querySelectorAll('[data-wake-watch]') || [];
    for (const el of pool) {
      const wid = el.dataset?.wakeWatch;
      const w = wid ? byId.get(wid) : null;
      if (!w) {
        continue;
      }
      const next = (el.dataset.wakePrefix || '') + this.wakeLabelFor(w);
      if (el.textContent !== next) {
        el.textContent = next;
      }
    }
  }

  async ensureMemoryLoaded() {
    if (this.memoryLoaded || this.memoryLoading || this.data?.memory) {
      this.memoryLoaded = Boolean(this.data?.memory);
      return;
    }
    this.memoryLoading = true;
    try {
      const res = await this.hooks.api('/api/dashboard/memory');
      if (!res.ok) {
        throw new Error(`HTTP ${res.status}`);
      }
      const payload = await res.json();
      this.data = { ...this.data, memory: payload.memory || {} };
      this.memoryLoaded = true;
      if (this.tab === 'memory') {
        this.renderBody({ quiet: true });
      }
    } catch (err) {
      this.hooks.notify?.(`加载记忆失败：${err?.message || '网络错误'}`);
    } finally {
      this.memoryLoading = false;
    }
  }

  renderLoading() {
    const body = this.bodyEl();
    if (body && !this.data) {
      body.replaceChildren(this.el('div', 'dash-empty', '正在汇总盯盘、用量与记忆…'));
    }
  }

  renderChrome() {
    for (const prefix of ['', 'm']) {
      const tabsBox = this.doc.getElementById(`${prefix}dashTabs`);
      if (tabsBox) {
        let btns = this.tabBtnsByBox.get(tabsBox);
        if (!btns || btns.some((b) => b.parentNode !== tabsBox)) {
          btns = TABS.map((t) => {
            const btn = this.el('button', 'settings-tab dash-tab', t.label);
            btn.type = 'button';
            btn.dataset.tab = t.id;
            btn.setAttribute('role', 'tab');
            btn.onclick = () => this.switchTab(t.id);
            return btn;
          });
          tabsBox.replaceChildren(...btns);
          this.tabBtnsByBox.set(tabsBox, btns);
        }
        TABS.forEach((t, i) => {
          const active = t.id === this.tab;
          const btn = btns[i];
          if (btn.classList.contains('active') !== active) {
            btn.classList.toggle('active', active);
          }
          const selected = active ? 'true' : 'false';
          if (btn.getAttribute('aria-selected') !== selected) {
            btn.setAttribute('aria-selected', selected);
          }
        });
      }
      const range = this.doc.getElementById(`${prefix}dashRange`);
      if (range) {
        const val = String(this.days);
        if (range.value !== val) {
          range.value = val;
        }
        if (!this.chromeWired.has(range)) {
          this.chromeWired.add(range);
          range.onchange = () => {
            const n = Number(range.value);
            this.days = RANGE_DAYS.includes(n) ? n : 14;
            this.usageData = null;
            this.usageTasks = null;
            void this.refresh();
          };
        }
      }
      const searchBtn = this.doc.getElementById(`${prefix}dashSearchBtn`);
      if (searchBtn) {
        searchBtn.onclick = () => {
          this.hooks.onOpenSearch?.();
        };
      }
      const refreshBtn = this.doc.getElementById(`${prefix}dashRefreshBtn`);
      if (refreshBtn && !this.chromeWired.has(refreshBtn)) {
        this.chromeWired.add(refreshBtn);
        refreshBtn.onclick = () => {
          this.summaryEtag = '';
          void this.refresh();
        };
      }
    }
  }

  switchTab(tab) {
    if (!TABS.some((t) => t.id === tab)) {
      return;
    }
    const changed = this.tab !== tab;
    this.tab = tab;
    this.hideTooltip();
    this.renderChrome();
    this.renderBody();
    if (changed) {
      const body = this.bodyEl();
      if (body) {
        body.scrollTop = 0;
      }
    }
    if (tab === 'specialists' && !this.usageData) {
      void this.loadUsageData();
    }
    if (tab === 'overview' && !this.dreaming) {
      void this.ensureDreamingLoaded({ quiet: true });
    }
  }

  renderBody({ quiet = false } = {}) {
    const body = this.bodyEl();
    if (!body || !this.data) {
      return;
    }
    const focused = this.doc.activeElement;
    const sameView = this.lastRenderedView === this.viewKey();
    if (
      this.tab === 'watches' &&
      sameView &&
      this.watchListEl &&
      isWithin(this.watchListEl, body)
    ) {
      const prevScroll = body.scrollTop;
      const listFocusKey =
        focused && isWithin(focused, this.watchListEl)
          ? focused.dataset?.focusKey || ''
          : '';
      this.syncNotifySummary();
      this.syncWatchesFilterChrome();
      this.renderWatchList(this.watchListEl);
      body.scrollTop = prevScroll;
      if (listFocusKey) {
        this.restoreBodyFocus(this.watchListEl, listFocusKey);
      }
      this.refreshRelativeTimes();
      return;
    }
    if (
      quiet &&
      this.tab === 'compactions' &&
      this.archiveDraftKey &&
      (this.archiveSubmitting ||
        (focused &&
          (focused.closest?.('.dash-comp-archive-form') ||
            focused.classList?.contains('dash-comp-note-input'))))
    ) {
      return;
    }
    const prevScrollTop = sameView ? body.scrollTop : 0;
    const detailsState = sameView ? this.snapshotDetails(body) : null;
    const bodyFocusKey =
      focused &&
      isWithin(focused, body) &&
      !(this.notifyCardEl && isWithin(focused, this.notifyCardEl))
        ? focused.dataset?.focusKey || ''
        : '';
    let focusState = null;
    if (this.notifyCardEl && isWithin(this.notifyCardEl, body)) {
      const active = this.doc.activeElement;
      if (active && isWithin(active, this.notifyCardEl)) {
        focusState = {
          el: active,
          start: active.selectionStart,
          end: active.selectionEnd,
        };
      }
      this.notifyCardEl.remove();
    }
    const prevScroll = quiet ? body.scrollTop : 0;
    for (const d of body.querySelectorAll('details[data-detail-key]') || []) {
      if (d.dataset?.detailKey) {
        this.detailState.set(d.dataset.detailKey, Boolean(d.open));
      }
    }
    const activeFilter = quiet && this.filterBarEl && isWithin(this.doc.activeElement, this.filterBarEl)
      ? this.doc.activeElement.dataset?.filterKey || ''
      : '';
    this._cancelFilterInput();
    body.replaceChildren();
    if (focusState) {
      const { el, start, end } = focusState;
      queueMicrotask(() => {
        el.focus?.();
        if (
          typeof start === 'number' &&
          typeof end === 'number' &&
          typeof el.setSelectionRange === 'function'
        ) {
          try {
            el.setSelectionRange(start, end);
          } catch {
            // Non-text inputs do not support selection ranges.
          }
        }
      });
    }
    if (this.tab === 'watches') {
      this.renderWatchesTab(body);
    } else if (this.tab === 'specialists') {
      this.renderSpecialistsTab(body);
    } else if (this.tab === 'compactions') {
      this.renderCompactionsTab(body);
    } else if (this.tab === 'memory') {
      this.renderMemoryTab(body);
    } else {
      this.renderOverviewTab(body);
    }
    for (const det of body.querySelectorAll('details[data-detail-key]') || []) {
      const key = det.dataset?.detailKey;
      if (this.archiveDraftKey && key === `comp_${this.archiveDraftKey}`) {
        det.open = true;
      } else if (key && this.detailState.has(key)) {
        det.open = this.detailState.get(key);
      }
    }
    if (sameView) {
      this.restoreDetails(body, detailsState);
      body.scrollTop = prevScrollTop;
    }
    if (quiet) {
      if (!sameView) {
        body.scrollTop = prevScroll;
      }
      const esc = (typeof CSS !== 'undefined' && CSS.escape) ? CSS.escape : (v) => String(v);
      if (activeFilter && this.filterBarEl) {
        const next = this.filterBarEl.querySelector(`[data-filter-key="${esc(activeFilter)}"]`);
        next?.focus?.();
      }
    }
    if (bodyFocusKey) {
      // Preserve focus across user-initiated view switches (segmented filter
      // buttons, Memory sidebar items) as well as same-view quiet polls.
      this.restoreBodyFocus(body, bodyFocusKey);
    }
    this.lastRenderedView = this.viewKey();
    this._lastViewKey = this.lastRenderedView;
    if (this.tab === 'memory' && !this.data?.memory) {
      void this.ensureMemoryLoaded();
    }
    if (
      this.tab === 'compactions' &&
      (!this.compactions || this.compactionsLoadedDays !== this.days)
    ) {
      void this.ensureCompactionsLoaded();
    }
  }

  async ensureCompactionsLoaded({ force = false } = {}) {
    if (this.compactionsLoading) {
      if (force) {
        this.compactionsPendingReload = true;
      }
      return;
    }
    if (!force && this.compactions && this.compactionsLoadedDays === this.days) {
      return;
    }
    this.compactionsLoading = true;
    this.compactionsPendingReload = false;
    const reqSeq = (this.compactionsReqSeq = (this.compactionsReqSeq || 0) + 1);
    const requestedDays = this.days;
    this.compactionsLoadingDays = requestedDays;
    let succeeded = false;
    try {
      const [compRes, casesRes] = await Promise.all([
        this.hooks.api(`/api/dashboard/compactions?days=${requestedDays}`),
        this.hooks.api('/api/dashboard/compactions/cases'),
      ]);
      if (!compRes || !compRes.ok) {
        throw new Error(`HTTP ${compRes ? compRes.status : 0}`);
      }
      const [compPayload, casesPayload] = await Promise.all([
        compRes.json(),
        casesRes && casesRes.ok ? casesRes.json().catch(() => null) : null,
      ]);
      if (reqSeq < (this.compactionsAppliedSeq || 0)) {
        return;
      }
      this.compactionsAppliedSeq = reqSeq;
      succeeded = true;
      if (requestedDays === this.days) {
        this.compactions = compPayload || {};
        this.compactionsLoadedDays = requestedDays;
        if (casesPayload && Array.isArray(casesPayload.cases)) {
          this.compactionCases = casesPayload.cases;
          this.compactionCli = casesPayload.cli_command || '';
        }
      } else {
        this.compactionsPendingReload = true;
      }
      if (this.tab === 'compactions') {
        this.renderBody({ quiet: true });
      }
    } catch {
      if (requestedDays === this.days && this.tab === 'compactions' && !this.compactions) {
        const body = this.bodyEl();
        body?.replaceChildren(
          this.el('div', 'dash-empty', '压缩统计加载失败，请稍后点击刷新重试。'),
        );
      }
    } finally {
      this.compactionsLoading = false;
      if (
        (succeeded || requestedDays !== this.days) &&
        this.opened &&
        (this.compactionsPendingReload || this.compactionsLoadedDays !== this.days) &&
        this.tab === 'compactions'
      ) {
        this.compactionsPendingReload = false;
        void this.ensureCompactionsLoaded({ force: true });
      }
    }
  }

  snapshotDetails(root) {
    const state = new Map();
    root?.querySelectorAll?.('details')?.forEach((d, i) => {
      const forceOpen =
        this.archiveDraftKey && d.dataset?.detailKey === `comp_${this.archiveDraftKey}`;
      state.set(d.dataset?.dashKey || `idx:${i}`, forceOpen ? true : Boolean(d.open));
    });
    return state;
  }

  restoreDetails(root, state) {
    if (!state?.size) {
      return;
    }
    root?.querySelectorAll?.('details')?.forEach((d, i) => {
      const key = d.dataset?.dashKey || `idx:${i}`;
      if (state.has(key)) {
        d.open = state.get(key);
      }
    });
  }

  restoreBodyFocus(root, focusKey) {
    const pool = root.querySelectorAll('[data-focus-key]') || [];
    for (const n of pool) {
      if (n.dataset?.focusKey === focusKey && !n.disabled) {
        n.focus?.();
        return;
      }
    }
  }

  _cancelFilterInput() {
    if (this.filterSearchTimer) {
      clearTimeout(this.filterSearchTimer);
      this.filterSearchTimer = null;
    }
    this.filterComposing = false;
  }

  kpiCard(label, value, sub, iconSvg) {
    const card = this.el('div', 'dash-kpi');
    const head = this.el('div', 'dash-kpi-head');
    head.appendChild(this.el('span', 'dash-kpi-label', label));
    if (iconSvg) {
      const ic = this.el('span', 'dash-kpi-icon');
      ic.innerHTML = iconSvg;
      head.appendChild(ic);
    }
    card.appendChild(head);
    card.appendChild(this.el('div', 'dash-kpi-value', value));
    if (sub) {
      card.appendChild(this.el('div', 'dash-kpi-sub', sub));
    }
    return card;
  }

  sectionCard(title, rightText, rightTab = '') {
    const card = this.el('section', 'dash-card');
    const head = this.el('div', 'dash-card-head');
    head.appendChild(this.el('h3', 'dash-card-title', title));
    if (rightText) {
      if (rightTab) {
        const btn = this.el('button', 'dash-card-link', rightText);
        btn.type = 'button';
        btn.onclick = () => this.switchTab(rightTab);
        head.appendChild(btn);
      } else {
        head.appendChild(this.el('span', 'dash-card-hint', rightText));
      }
    }
    card.appendChild(head);
    return card;
  }

  actionQueue() {
    if (this.summary?.action_queue) {
      return this.summary.action_queue;
    }
    const ov = this.data?.overview || {};
    const attention = Array.isArray(ov.attention_tasks) ? ov.attention_tasks : [];
    return {
      need_decision: attention.filter((t) => t.status === 'need_decision'),
      recent_failures: [],
      active: attention.filter((t) => t.status !== 'need_decision'),
      abnormal_watches: [],
    };
  }

  navigateToTask(t) {
    if (!t?.thread_key) {
      return;
    }
    this.close();
    this.hooks.onNavigateThread?.(t.thread_key, {
      task_id: t.task_id || '',
      turn: t.turn || 0,
      event_seq: t.event_seq || 0,
      specialist: t.specialist || 'main',
    });
  }

  actionRow(t, group) {
    const row = this.el('button', `dash-action-row is-${group}`);
    row.type = 'button';
    const st = this.el(
      'span',
      `dash-state-badge st-${t.status || 'running'}`,
      TASK_STATUS_LABELS[t.status] || t.status || '待处理',
    );
    const main = this.el('div', 'dash-action-main');
    const titleText = cleanTaskTitle(t.title || t.thread_title) || t.task_id || '未命名任务';
    const titleEl = this.el('div', 'dash-action-title', titleText);
    titleEl.title = titleText;
    const parts = [t.specialist || 'main'];
    if (group === 'need_decision' && t.waiting_seconds !== undefined) {
      parts.push(`已等 ${formatDuration(t.waiting_seconds)}`);
    } else if (group === 'active' && t.elapsed_seconds !== undefined) {
      parts.push(`已跑 ${formatDuration(t.elapsed_seconds)}`);
    } else {
      const when = formatTaskTime(t.updated_at || t.created_at);
      if (when) {
        parts.push(when);
      }
    }
    const reason = t.waiting_brief || t.error_summary || '';
    if (reason) {
      parts.push(reason);
    }
    const sub = this.el(
      'div',
      `dash-action-sub${group === 'recent_failures' ? ' st-failed' : ''}`,
      parts.join(' · '),
    );
    sub.title = reason || titleText;
    main.append(titleEl, sub);
    row.append(st, main, this.el('span', 'dash-task-chevron', '›'));
    row.onclick = () => this.navigateToTask(t);
    return row;
  }

  renderActionQueue() {
    const aq = this.actionQueue();
    const groups = [
      ['need_decision', '待拍板', aq.need_decision || []],
      ['recent_failures', '近 24h 失败 / 受阻', aq.recent_failures || []],
      ['active', '运行 / 排队中', aq.active || []],
    ];
    const total = groups.reduce((s, [, , list]) => s + list.length, 0);
    const card = this.sectionCard(
      '需要你处理',
      total ? `${total} 项 · 点击直达任务位置` : '当前无需拍板或处理异常',
    );
    card.classList.add('dash-action-card');
    if (!total) {
      card.appendChild(
        this.el('div', 'dash-empty sm', '暂无待拍板、失败或进行中的任务'),
      );
      return card;
    }
    for (const [key, label, list] of groups) {
      if (!list.length) {
        continue;
      }
      const sec = this.el('div', 'dash-action-group');
      sec.appendChild(
        this.el('div', `dash-action-group-title is-${key}`, `${label} (${list.length})`),
      );
      for (const t of list.slice(0, 6)) {
        sec.appendChild(this.actionRow(t, key));
      }
      card.appendChild(sec);
    }
    return card;
  }

  openBudgetEditor(host, restore, limit) {
    const state = this.budgetEdit || {
      value: limit > 0 ? String(limit) : '',
    };
    this.budgetEdit = state;
    const editor = this.renderBudgetEditor(limit, () => {
      this.budgetEdit = null;
      restore();
    });
    host.replaceChildren(editor);
    const input = editor.querySelector('.dash-budget-input');
    if (input && typeof input.focus === 'function') {
      input.focus();
    }
  }

  renderBudgetEditor(limit, onClose) {
    const state = this.budgetEdit || {
      value: limit > 0 ? String(limit) : '',
    };
    this.budgetEdit = state;
    const form = this.el('div', 'dash-budget-editor');
    const input = this.el('input', 'dash-budget-input');
    input.type = 'number';
    input.min = '0';
    input.max = '100000';
    input.step = '0.5';
    input.inputMode = 'decimal';
    input.placeholder = '每日预算 (USD)';
    input.setAttribute('aria-label', '每日预算上限（美元）');
    input.value = state.value;
    input.oninput = () => {
      state.value = String(input.value ?? '');
    };
    const saveBtn = this.el('button', 'dash-budget-btn is-primary', '保存');
    saveBtn.type = 'button';
    const cancelBtn = this.el('button', 'dash-budget-btn', '取消');
    cancelBtn.type = 'button';
    const hint = this.el('span', 'dash-budget-hint muted', '');
    let saving = false;
    const setBusy = (busy) => {
      saving = busy;
      saveBtn.disabled = busy;
      cancelBtn.disabled = busy;
      input.disabled = busy;
    };
    const close = () => {
      if (typeof onClose === 'function') {
        onClose();
      }
    };
    const submit = async () => {
      if (saving) {
        return;
      }
      const raw = String(input.value ?? '').trim();
      const value = Number(raw);
      if (raw === '' || !Number.isFinite(value) || value < 0 || value > 100000) {
        hint.textContent = '请输入 0 ~ 100000 的数字';
        this.hooks.notify?.('每日预算需为 0 ~ 100000 的数字（美元）');
        return;
      }
      setBusy(true);
      hint.textContent = '保存中…';
      try {
        const res = await this.hooks.api('/api/dashboard/budget', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ daily_warn_usd: value }),
        });
        if (!res || !res.ok) {
          const status = res ? Number(res.status) : 0;
          throw new Error(BUDGET_SAVE_ERRORS[status] || BUDGET_SAVE_FALLBACK_ERROR);
        }
        this.summaryEtag = '';
        this.budgetEdit = null;
        close();
        await this.refresh(true);
      } catch (err) {
        setBusy(false);
        hint.textContent = '';
        this.hooks.notify?.(`保存每日预算失败：${err?.message || '网络错误'}`);
      }
    };
    saveBtn.onclick = submit;
    cancelBtn.onclick = close;
    input.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter') {
        ev.preventDefault?.();
        submit();
      } else if (ev.key === 'Escape') {
        close();
      }
    });
    form.append(input, saveBtn, cancelBtn, hint);
    return form;
  }

  budgetEditButton(label) {
    const btn = this.el('button', 'dash-budget-edit', label);
    btn.type = 'button';
    return btn;
  }

  renderTodayReport() {
    const ov = this.data?.overview || {};
    const today = this.summary?.today || {};
    const budget = this.summary?.budget || {};
    const inTok = today.input_tokens !== undefined
      ? Number(today.input_tokens) || 0
      : Number(ov.today_bj_input_tokens ?? ov.today_input_tokens ?? 0);
    const outTok = today.output_tokens !== undefined
      ? Number(today.output_tokens) || 0
      : Number(ov.today_bj_output_tokens ?? ov.today_output_tokens ?? 0);
    const cached = Number(today.cached_tokens) || 0;
    const cost = today.est_cost_usd !== undefined
      ? Number(today.est_cost_usd) || 0
      : Number(ov.today_cost_usd) || 0;
    const calls = Number(today.calls ?? today.total_calls) || 0;
    const errCalls = Number(today.error_calls) || 0;
    const hitRate = today.cache_hit_rate !== undefined && today.cache_hit_rate !== null
      ? Number(today.cache_hit_rate)
      : (inTok > 0 ? Math.min(1, cached / inTok) : 0);

    const card = this.sectionCard('今日战报', '按北京时间 (UTC+8) 统计');
    card.classList.add('dash-today-card');
    const kpis = this.el('div', 'dash-kpi-grid');
    const callsKpi = this.kpiCard(
      '今日调用 / 报错',
      errCalls > 0 ? `${calls} / ${errCalls} 错` : String(calls),
      errCalls > 0 ? '存在模型调用错误' : '调用正常',
      renderWatchStateIcon(errCalls > 0 ? 'failed' : 'done'),
    );
    if (errCalls > 0) {
      callsKpi.classList.add('has-error');
    }
    kpis.append(
      this.kpiCard(
        '今日花费',
        formatUsd(cost),
        '今日已消耗预算',
        renderSpecialistAvatar('eval'),
      ),
      this.kpiCard(
        '今日 Tokens',
        formatCompactTokens(inTok + outTok),
        `入 ${formatCompactTokens(inTok)} / 出 ${formatCompactTokens(outTok)}`,
        renderSpecialistAvatar('coder'),
      ),
      this.kpiCard(
        '缓存命中率',
        `${Math.round(hitRate * 100)}%`,
        `命中 ${formatCompactTokens(cached)}`,
        renderSpecialistAvatar('top_talent'),
      ),
      callsKpi,
    );
    card.appendChild(kpis);

    const limit = Number(budget.daily_warn_usd) || 0;
    const barWrap = this.el('div', 'dash-budget-wrap');
    if (limit > 0) {
      const ratio = budget.ratio !== undefined ? Number(budget.ratio) || 0 : cost / limit;
      const exceeded = Boolean(budget.exceeded) || ratio >= 1;
      const head = this.el('div', `dash-budget-head${exceeded ? ' is-exceeded' : ''}`);
      const right = this.el('div', 'dash-budget-head-right');
      const tag = this.el(
        'span',
        exceeded ? 'dash-budget-tag is-exceeded' : 'dash-budget-tag',
        exceeded ? `已超支 ${Math.round(ratio * 100)}%` : `${Math.round(ratio * 100)}%`,
      );
      const editBtn = this.budgetEditButton('调整');
      const restore = () => right.replaceChildren(tag, editBtn);
      editBtn.onclick = () => this.openBudgetEditor(right, restore, limit);
      restore();
      if (this.budgetEdit) {
        this.openBudgetEditor(right, restore, limit);
      }
      head.append(
        this.el('span', '', `预算进度 ${formatUsd(cost)} / ${formatUsd(limit)}`),
        right,
      );
      const track = this.el('div', 'dash-budget-bar');
      const fill = this.el('div', `dash-budget-fill${exceeded ? ' is-exceeded' : ''}`);
      fill.style.width = `${Math.min(100, Math.max(0, ratio * 100))}%`;
      track.appendChild(fill);
      barWrap.append(head, track);
    } else {
      const head = this.el('div', 'dash-budget-head muted');
      const right = this.el('div', 'dash-budget-head-right');
      const editBtn = this.budgetEditButton('设置每日预算');
      const restore = () => right.replaceChildren(editBtn);
      editBtn.onclick = () => this.openBudgetEditor(right, restore, 0);
      restore();
      if (this.budgetEdit) {
        this.openBudgetEditor(right, restore, 0);
      }
      head.append(
        this.el('span', '', '未配置每日预算告警线（设为 0 即关闭告警）'),
        right,
      );
      barWrap.appendChild(head);
    }
    card.appendChild(barWrap);
    return card;
  }

  renderDreamingBrief() {
    const card = this.sectionCard('最近一次 Dreaming', '记忆自动整理');
    const run = this.dreaming?.runs?.[0] || null;
    const status = this.dreaming?.status || {};
    if (!run) {
      card.appendChild(
        this.el(
          'div',
          'dash-empty sm',
          this.dreaming ? '暂无记忆整理批次记录' : '正在读取最近一次记忆整理…',
        ),
      );
    } else {
      const line = this.el('div', 'dash-dreaming-line');
      const stKey = run.status === 'ok' ? 'done' : (run.status || 'done');
      line.append(
        this.el('span', `dash-state-badge st-${stKey}`, run.status || 'done'),
        this.el('span', 'dash-dreaming-model', run.model_id || status.model_id || '-'),
        this.el('span', 'muted', formatTaskTime(run.started_at)),
      );
      const stats = this.el(
        'div',
        'dash-dreaming-stats',
        `+${run.added_count || 0} 新增 · ~${run.updated_count || 0} 更新 · ` +
          `-${run.archived_count || 0} 归档 · 拦截 ${run.gate0_skipped || 0}`,
      );
      const cost = this.el(
        'div',
        'dash-dreaming-cost muted',
        `${formatCompactTokens((run.input_tokens || 0) + (run.output_tokens || 0))} tok · ` +
          `${formatUsd(run.est_cost_usd || 0)} · ${formatDuration((run.latency_ms || 0) / 1000)}`,
      );
      card.append(line, stats, cost);
    }
    const actions = this.el('div', 'dash-dreaming-actions');
    const viewBtn = this.el('button', 'btn subtle sm', '查看 Dreaming 记录 →');
    viewBtn.type = 'button';
    viewBtn.onclick = () => {
      this.switchTab('memory');
      this.switchMemoryView('runs');
    };
    actions.appendChild(viewBtn);
    card.appendChild(actions);
    return card;
  }

  renderOverviewTab(body) {
    const aq = this.actionQueue();
    const hero = this.el('div', 'dash-command-grid');
    hero.appendChild(this.renderActionQueue());
    const rightCol = this.el('div', 'dash-today-col');
    rightCol.append(this.renderTodayReport(), this.renderDreamingBrief());
    hero.appendChild(rightCol);
    body.appendChild(hero);

    const ov = this.data.overview || {};
    const upcoming = Array.isArray(ov.upcoming_wakes) ? ov.upcoming_wakes : [];
    if (upcoming.length) {
      const upCard = this.sectionCard('即将触发', `${upcoming.length} 项`);
      const upList = this.el('div', 'dash-compact-list');
      for (const w of upcoming) {
        const row = this.el('button', 'dash-upcoming-row');
        row.type = 'button';
        const title = this.el('strong', 'dash-upcoming-title', w.name || w.watch_id);
        title.title = w.name || w.watch_id;
        const wakeEl = this.el('span', 'muted', this.wakeLabelFor(w));
        wakeEl.dataset.wakeWatch = String(w.watch_id || '');
        row.append(
          this.el('span', `dash-state-badge st-${w.state}`, w.kind === 'schedule' ? '定时' : '盯盘'),
          title,
          wakeEl,
        );
        row.onclick = () => {
          this.close();
          this.hooks.onNavigateThread?.(w.owner_thread_key);
        };
        upList.appendChild(row);
      }
      upCard.appendChild(upList);
      body.appendChild(upCard);
    }

    const rawAbnormal =
      (this.summary && this.summary.abnormal_watches) || aq.abnormal_watches || [];
    const abnormal = Array.isArray(rawAbnormal) ? rawAbnormal : [];
    const bottomRow = this.el('div', 'dash-grid-1-1');
    const watchCard = this.sectionCard(
      abnormal.length ? `异常自动化 (${abnormal.length})` : '自动化动态',
      '查看全部 →',
      'watches',
    );
    if (abnormal.length) {
      const banner = this.el(
        'button',
        'dash-abnormal-strip',
        `⚠ ${abnormal.length} 项自动化失败或预算耗尽，点击查看处理 →`,
      );
      banner.type = 'button';
      banner.onclick = () => this.switchTab('watches');
      watchCard.appendChild(banner);
    }
    const rankWatch = (w) => (
      w.budget_exhausted ||
      w.state === 'failed' ||
      w.state === 'need_decision' ||
      Number(w.consecutive_failures) >= 2
        ? 0
        : 1
    );
    const activeWatches = this.watches
      .filter((w) => w.state !== 'done')
      .sort((a, b) => rankWatch(a) - rankWatch(b))
      .slice(0, 4);
    if (!activeWatches.length) {
      watchCard.appendChild(this.el('div', 'dash-empty sm', '暂无进行中的盯盘或定时'));
    } else {
      const list = this.el('div', 'dash-compact-list');
      activeWatches.forEach((w) => list.appendChild(this.compactWatchRow(w)));
      watchCard.appendChild(list);
    }
    bottomRow.appendChild(watchCard);

    const actCard = this.sectionCard('最新任务动态', '用量与成本 →', 'specialists');
    const recent = (this.data.specialists || [])
      .flatMap((s) => s.recent_tasks || [])
      .sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)))
      .slice(0, 4);
    if (!recent.length) {
      actCard.appendChild(this.el('div', 'dash-empty sm', '暂无任务记录'));
    } else {
      const list = this.el('div', 'dash-compact-list');
      recent.forEach((t) => list.appendChild(this.taskRow(t)));
      actCard.appendChild(list);
    }
    bottomRow.appendChild(actCard);
    body.appendChild(bottomRow);

    const chartDetails = this.el('details', 'dash-card dash-secondary-charts');
    chartDetails.open = this.detailState.has('overview-charts')
      ? Boolean(this.detailState.get('overview-charts'))
      : true;
    chartDetails.dataset.detailKey = 'overview-charts';
    chartDetails.appendChild(
      this.el('summary', 'dash-secondary-summary', `历史用量趋势速览（近 ${Math.max(7, this.days)} 天）`),
    );
    const chartsRow = this.el('div', 'dash-grid-2-1');
    const trendCard = this.el('div', 'dash-subcard');
    trendCard.appendChild(
      this.el('div', 'dash-card-hint', '面积：输入+输出 Tokens · 柱：缓存命中'),
    );
    const chartWrap = this.el('div', 'dash-chart-wrap');
    chartWrap.innerHTML = renderUsageTrendChart(this.data.usage_daily || []);
    const tooltip = this.el('div', 'dash-tooltip hidden');
    chartWrap.appendChild(tooltip);
    this.bindChartHover(chartWrap, tooltip);
    trendCard.appendChild(chartWrap);
    chartsRow.appendChild(trendCard);

    const donutCard = this.el('div', 'dash-subcard');
    donutCard.appendChild(this.el('div', 'dash-card-hint', '分身 Token 占比'));
    const donutBox = this.el('div', 'dash-donut-wrap');
    donutBox.innerHTML = renderSpecialistDonut(this.data.specialists || []);
    donutCard.appendChild(donutBox);
    donutCard.appendChild(this.buildDonutLegend(this.data.specialists || []));
    chartsRow.appendChild(donutCard);
    chartDetails.appendChild(chartsRow);
    body.appendChild(chartDetails);
  }

  bindChartHover(wrap, tooltip) {
    const show = (target) => {
      if (!target || !target.dataset) {
        return;
      }
      const svg = wrap.querySelector('svg');
      const cross = wrap.querySelector('.dash-crosshair');
      if (svg && cross) {
        cross.setAttribute('visibility', 'visible');
        const x = target.dataset.x || '0';
        const y = target.dataset.y || '0';
        const ln = cross.querySelector('.dash-crosshair-line');
        const dot = cross.querySelector('.dash-crosshair-dot');
        ln?.setAttribute('x1', x);
        ln?.setAttribute('x2', x);
        dot?.setAttribute('cx', x);
        dot?.setAttribute('cy', y);
      }
      tooltip.replaceChildren();
      tooltip.appendChild(this.el('div', 'dash-tip-title', target.dataset.day || ''));
      const rows = [
        ['输入', target.dataset.in],
        ['输出', target.dataset.out],
        ['缓存', target.dataset.cached],
      ];
      rows.forEach(([k, v]) => {
        tooltip.appendChild(
          this.el('div', 'dash-tip-row', `${k}  ${formatCompactTokens(v)}`),
        );
      });
      tooltip.appendChild(
        this.el('div', 'dash-tip-row muted', `预估 ${formatUsd(target.dataset.cost)}`),
      );
      tooltip.classList.remove('hidden');
      const wrapW = wrap.clientWidth || 640;
      const xRatio = (Number(target.dataset.x) || 0) / 720;
      const left = Math.max(8, Math.min(wrapW - 168, xRatio * wrapW + 12));
      tooltip.style.left = `${Math.round(left)}px`;
      tooltip.style.top = '12px';
    };
    const hide = () => {
      tooltip.classList.add('hidden');
      wrap.querySelector('.dash-crosshair')?.setAttribute('visibility', 'hidden');
    };
    wrap.addEventListener('mousemove', (ev) => {
      const hit = ev.target?.closest?.('.dash-hit');
      if (hit) {
        show(hit);
      }
    });
    wrap.addEventListener('focusin', (ev) => {
      const hit = ev.target?.closest?.('.dash-hit');
      if (hit) {
        show(hit);
      }
    });
    wrap.addEventListener('mouseleave', hide);
    wrap.addEventListener('focusout', hide);
  }

  hideTooltip() {
    this.doc.querySelectorAll('.dash-tooltip').forEach((t) => t.classList.add('hidden'));
    this.doc.querySelectorAll('.dash-crosshair').forEach((c) => c.setAttribute('visibility', 'hidden'));
  }

  buildDonutLegend(specialists) {
    const box = this.el('div', 'dash-donut-legend');
    const total = specialists.reduce(
      (sum, s) => sum + (s.input_tokens || 0) + (s.output_tokens || 0),
      0,
    );
    specialists.forEach((s) => {
      const tok = (s.input_tokens || 0) + (s.output_tokens || 0);
      const pct = total > 0 ? Math.round((tok / total) * 100) : 0;
      const row = this.el('div', 'dash-legend-row');
      const av = this.el('span', 'dash-legend-avatar');
      av.innerHTML = renderSpecialistAvatar(s.specialist);
      const nameCol = this.el('div', 'dash-legend-name');
      nameCol.appendChild(this.el('div', 'dash-legend-title', s.specialist));
      nameCol.appendChild(
        this.el('div', 'dash-legend-role', SPEC_META[s.specialist]?.role || ''),
      );
      const valCol = this.el('div', 'dash-legend-val');
      valCol.appendChild(
        this.el('div', 'dash-legend-tokens', `${formatCompactTokens(tok)} · ${pct}%`),
      );
      valCol.appendChild(
        this.el('div', 'dash-legend-sub', `完成 ${s.tasks_done || 0} 任务`),
      );
      row.append(av, nameCol, valCol);
      box.appendChild(row);
    });
    return box;
  }

  compactWatchRow(w) {
    const row = this.el('div', 'dash-compact-row');
    const st = this.el('span', `dash-state-badge st-${w.state}`);
    st.innerHTML = renderWatchStateIcon(w.state);
    st.appendChild(this.el('span', '', watchStateLabel(w.state)));
    const main = this.el('div', 'dash-compact-main');
    const titleText = w.name || w.watch_id;
    const titleEl = this.el('div', 'dash-compact-title', titleText);
    titleEl.title = titleText;
    const kindLabel = w.kind === 'schedule' ? '定时提醒' : '盯盘';
    const targetLabel =
      watchTargetValue(w) === 'feishu_dm' ? '飞书推送' : '仅 Web';
    const wakePrefix = `${kindLabel} · ${targetLabel} · `;
    const subEl = this.el(
      'div',
      'dash-compact-sub',
      wakePrefix + this.wakeLabelFor(w),
    );
    subEl.dataset.wakeWatch = String(w.watch_id || '');
    subEl.dataset.wakePrefix = wakePrefix;
    main.append(titleEl, subEl);
    row.append(st, main);
    return row;
  }

  taskRow(t) {
    const row = this.el('button', 'dash-task-row');
    row.type = 'button';
    row.dataset.focusKey = `task:${t.task_id || ''}`;
    const av = this.el('span', 'dash-task-avatar');
    av.innerHTML = renderSpecialistAvatar(t.specialist);
    const titleText = cleanTaskTitle(t.title) || t.task_id;
    const titleEl = this.el('div', 'dash-compact-title', titleText);
    titleEl.title = titleText;
    const statusKey = Object.hasOwn(TASK_STATUS_LABELS, t.status) ? t.status : '';
    const statusCls = statusKey ? ` st-${statusKey}` : '';
    const label = TASK_STATUS_LABELS[statusKey] || t.status || '未知';
    const when = formatTaskTime(t.updated_at || t.created_at);
    const sub = `${t.specialist} · ${label}${when ? ` · ${when}` : ''}`;
    const body = this.el('div', 'dash-compact-main');
    body.append(titleEl, this.el('div', `dash-compact-sub${statusCls}`, sub));
    row.append(av, body, this.el('span', 'dash-task-chevron', '›'));
    row.onclick = () => this.navigateToTask(t);
    return row;
  }

  ensureNotifyCard() {
    if (this.notifyCardEl) {
      return this.notifyCardEl;
    }
    const card = this.el('section', 'dash-card dash-notify-card');
    const head = this.el('div', 'dash-notify-head');
    const main = this.el('div', 'dash-notify-main');
    const titleRow = this.el('div', 'dash-notify-title-row');
    this.notifyDotEl = this.el('span', 'dash-notify-dot is-off');
    titleRow.append(
      this.notifyDotEl,
      this.el('span', 'dash-notify-title', '通知与投递（飞书 IM）'),
    );
    this.notifySummaryEl = this.el('div', 'dash-notify-summary muted');
    main.append(titleRow, this.notifySummaryEl);

    const right = this.el('div', 'dash-notify-controls');
    this.notifyCountsEl = this.el('span', 'dash-kind-tag');
    this.notifyToggleBtn = this.el('button', 'btn subtle sm', '连接与投递设置');
    this.notifyToggleBtn.type = 'button';
    this.notifyToggleBtn.setAttribute('aria-expanded', 'false');
    this.notifyToggleBtn.onclick = () => {
      this.imExpanded = !this.imExpanded;
      this.syncNotifyCard();
      if (this.imExpanded && !this.imMounted) {
        this.imSettings.mount(this.notifyBodyEl);
        this.imMounted = true;
        void this.imSettings.load();
      }
    };
    right.append(this.notifyCountsEl, this.notifyToggleBtn);
    head.append(main, right);

    this.notifyBodyEl = this.el('div', 'dash-notify-body hidden');
    card.append(head, this.notifyBodyEl);
    this.notifyCardEl = card;
    this.syncNotifyCard();
    return card;
  }

  syncNotifyCard() {
    if (!this.notifyCardEl) {
      return;
    }
    this.notifyBodyEl.classList.toggle('hidden', !this.imExpanded);
    this.notifyToggleBtn.setAttribute(
      'aria-expanded',
      this.imExpanded ? 'true' : 'false',
    );
    this.notifyToggleBtn.textContent = this.imExpanded
      ? '收起设置'
      : '连接与投递设置';
    this.syncNotifySummary();
  }

  syncNotifySummary() {
    if (!this.notifyCardEl) {
      return;
    }
    const im = this.imStatus;
    const connected = Boolean(im?.enabled && im?.connected);
    this.notifyDotEl.classList.toggle('is-on', connected);
    this.notifyDotEl.classList.toggle('is-off', !connected);
    let text = '正在检测飞书连接状态…';
    if (im) {
      if (im.unavailable) {
        text = '当前部署未挂载飞书配置存储 · 盯盘结果在 Web 站内展示';
      } else if (!im.enabled) {
        text = '飞书 IM 已停用 · 盯盘结果仅在 Web 站内展示';
      } else if (!im.connected) {
        text = '飞书未连接 · 盯盘结果暂在 Web 站内展示';
      } else if (im.home) {
        text = `飞书已连接 · 默认投递口：${im.home}`;
      } else {
        text = '飞书已连接 · 未绑定默认投递口（在飞书目标会话发 /set-home 绑定）';
      }
    }
    this.notifySummaryEl.textContent = text;
    const feishuCount = this.watches.filter(
      (w) => watchTargetValue(w) === 'feishu_dm',
    ).length;
    const webCount = this.watches.length - feishuCount;
    this.notifyCountsEl.textContent = `飞书 ${feishuCount} · Web ${webCount}`;
  }

  watchTargetHintText(w) {
    if (watchTargetValue(w) !== 'feishu_dm') {
      return '';
    }
    const im = this.imStatus;
    if (!im || !im.enabled || !im.connected) {
      return '飞书未连接：当前结果会先在 Web 展示，连接后自动推送。';
    }
    if (!im.home) {
      return '未绑定默认投递口：在飞书私聊或目标群聊发送 /set-home 后即可推送。';
    }
    return '';
  }

  async changeWatchTarget(w, select, hintEl) {
    const watchId = String(w?.watch_id || '');
    if (!watchId || this.targetPending.has(watchId)) {
      return;
    }
    const prev = watchTargetValue(w);
    const next = select.value === 'feishu_dm' ? 'feishu_dm' : 'web';
    if (prev === next) {
      return;
    }
    const live = this.watches.find((x) => x.watch_id === w.watch_id) || w;
    const seq = (this.targetSeq = (this.targetSeq || 0) + 1);
    this.targetSeqById.set(watchId, seq);
    this.targetPatchSeqById.set(watchId, ++this._clock);
    this.targetOverrides.set(watchId, next);
    live.target_source = next;
    w.target_source = next;
    hintEl.textContent = this.watchTargetHintText(w);
    hintEl.classList.toggle('hidden', !hintEl.textContent);
    this.syncNotifySummary();
    this.targetPending.add(watchId);
    select.disabled = true;
    try {
      const r = await this.hooks.api(
        `/api/watches/${encodeURIComponent(w.watch_id)}`,
        {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ target_source: next }),
        },
      );
      const data = r && typeof r.json === 'function'
        ? await r.json().catch(() => ({}))
        : {};
      if (this.targetSeqById.get(watchId) !== seq) {
        return;
      }
      if (!r || !r.ok || data?.ok === false) {
        throw new Error(data?.error || String(r?.status || '网络错误'));
      }
      const confirmed = data.watch?.target_source || next;
      this.targetOverrides.set(watchId, confirmed);
      const current = this.watches.find((x) => x.watch_id === watchId) || live;
      current.target_source = confirmed;
      w.target_source = confirmed;
      this.syncNotifySummary();
      this.hooks.notify?.(
        next === 'feishu_dm'
          ? `已将「${w.name || w.watch_id}」设为飞书推送`
          : `已将「${w.name || w.watch_id}」设为仅 Web 展示`,
      );
    } catch (err) {
      if (this.targetSeqById.get(watchId) !== seq) {
        return;
      }
      this.targetOverrides.delete(watchId);
      const current = this.watches.find((x) => x.watch_id === watchId) || live;
      current.target_source = prev;
      live.target_source = prev;
      w.target_source = prev;
      select.value = prev;
      hintEl.textContent = this.watchTargetHintText(w);
      hintEl.classList.toggle('hidden', !hintEl.textContent);
      this.syncNotifySummary();
      this.hooks.notify?.(`更新投递渠道失败：${err?.message || err}`);
    } finally {
      if (this.targetSeqById.get(watchId) === seq) {
        this.targetSeqById.delete(watchId);
        this.targetPending.delete(watchId);
        select.disabled = false;
        const selects =
          this.watchListEl?.querySelectorAll?.('.dash-watch-target') || [];
        for (const el of selects) {
          if (el.dataset?.watchId === watchId) {
            el.disabled = false;
            const latest = this.watches.find((x) => x.watch_id === watchId) || w;
            el.value = watchTargetValue(latest);
          }
        }
      }
    }
  }

  filteredWatches() {
    const f = this.automationFilters;
    const kind = this.watchFilter && this.watchFilter !== f.kind ? this.watchFilter : f.kind;
    const q = String(f.q || '').trim().toLowerCase();
    const list = (this.watches || []).filter((w) => {
      const isSched = w.kind === 'schedule' || Boolean(w.schedule_id);
      if (kind === 'schedule' && !isSched) {
        return false;
      }
      if (kind === 'watch' && isSched) {
        return false;
      }
      const eff = effectiveWatchStatus(w);
      if (f.status === 'active' && w.state === 'done' && !['running', 'queued', 'need_decision', 'failed'].includes(eff)) {
        return false;
      }
      if (f.status === 'running' && eff !== 'running' && eff !== 'queued' && w.state !== 'active') {
        return false;
      }
      if (f.status === 'need_decision' && eff !== 'need_decision' && eff !== 'blocked') {
        return false;
      }
      if (f.status === 'sleeping' && !['sleeping', 'waiting_event', 'planning'].includes(eff)) {
        return false;
      }
      if (f.status === 'paused' && w.state !== 'paused') {
        return false;
      }
      if (f.status === 'failed' && eff !== 'failed') {
        return false;
      }
      if (f.status === 'done' && !(w.state === 'done' && !['running', 'queued', 'need_decision', 'failed'].includes(eff))) {
        return false;
      }
      if (f.target !== 'all' && watchTargetValue(w) !== f.target) {
        return false;
      }
      if (f.group === 'ungrouped' && w.group_id) {
        return false;
      }
      if (f.group && f.group !== 'ungrouped' && String(w.group_id || '') !== f.group) {
        return false;
      }
      if (q) {
        const hay = `${w.name || ''} ${w.goal || ''} ${w.cron_expr || ''} ${w.group_name || ''}`.toLowerCase();
        if (!hay.includes(q)) {
          return false;
        }
      }
      return true;
    });
    return list.sort((a, b) => {
      const aDone = a.state === 'done' ? 1 : 0;
      const bDone = b.state === 'done' ? 1 : 0;
      if (aDone !== bDone) {
        return aDone - bDone;
      }
      const aRun = ['running', 'queued', 'active'].includes(effectiveWatchStatus(a)) ? 0 : 1;
      const bRun = ['running', 'queued', 'active'].includes(effectiveWatchStatus(b)) ? 0 : 1;
      if (aRun !== bRun) {
        return aRun - bRun;
      }
      const ta = Date.parse(a.display_next_at || a.next_check_at || a.last_run_at || '') || 0;
      const tb = Date.parse(b.display_next_at || b.next_check_at || b.last_run_at || '') || 0;
      return aDone ? tb - ta : ta - tb;
    });
  }

  _buildFilterSelect(key, label, options) {
    const sel = this.el('select', 'dash-select dash-filter-select');
    sel.dataset.filterKey = key;
    sel.dataset.focusKey = `watch-filter:${key}`;
    sel.setAttribute('aria-label', label);
    for (const [val, text] of options) {
      const opt = this.el('option', '', text);
      opt.value = val;
      sel.appendChild(opt);
    }
    sel.value = this.automationFilters[key];
    sel.onchange = () => {
      this.automationFilters = { ...this.automationFilters, [key]: sel.value };
      this._saveAutomationFilters();
      this.lastRenderedView = this.viewKey();
      this._lastViewKey = this.lastRenderedView;
      this.syncWatchesFilterChrome();
      if (this.watchListEl) {
        this.renderWatchList(this.watchListEl);
      }
    };
    return sel;
  }

  renderWatchesTab(body) {
    this.syncNotifySummary();
    body.appendChild(this.ensureNotifyCard());
    const bar = this.el('div', 'dash-filter-bar');
    this.filterBarEl = bar;
    const f = this.automationFilters;
    const counts = { all: 0, schedule: 0, watch: 0 };
    for (const w of this.watches || []) {
      if (w.state === 'done' && effectiveWatchStatus(w) === 'done') {
        continue;
      }
      counts.all += 1;
      if (w.kind === 'schedule' || w.schedule_id) {
        counts.schedule += 1;
      } else {
        counts.watch += 1;
      }
    }
    const seg = this.el('div', 'dash-seg dash-filter-types');
    this.filterKindBtns = {};
    [
      ['all', `全部 ${counts.all}`],
      ['schedule', `定时提醒 ${counts.schedule}`],
      ['watch', `盯盘 ${counts.watch}`],
    ].forEach(([id, label]) => {
      const btn = this.el('button', `dash-seg-btn${f.kind === id ? ' active' : ''}`, label);
      btn.type = 'button';
      btn.dataset.focusKey = `watch-filter-kind:${id}`;
      btn.onclick = () => {
        this.watchFilter = id;
        this.automationFilters = { ...this.automationFilters, kind: id };
        this._saveAutomationFilters();
        this.renderBody({ quiet: true });
      };
      this.filterKindBtns[id] = btn;
      seg.appendChild(btn);
    });
    bar.appendChild(seg);
    bar.appendChild(this._buildFilterSelect('status', '按状态筛选', [
      ['active', '状态：未结束'],
      ['running', '状态：运行中'],
      ['need_decision', '状态：待拍板/受阻'],
      ['sleeping', '状态：休眠待唤醒'],
      ['paused', '状态：已暂停'],
      ['failed', '状态：失败'],
      ['done', '状态：已结束'],
      ['all', '状态：全部'],
    ]));
    bar.appendChild(this._buildFilterSelect('target', '按投递渠道筛选', [
      ['all', '渠道：全部'],
      ['feishu_dm', '渠道：飞书推送'],
      ['web', '渠道：仅 Web'],
    ]));
    const groupOpts = [['', '分组：全部'], ['ungrouped', '分组：未分组']];
    for (const g of this.data?.groups || []) {
      groupOpts.push([g.group_id, `分组：${g.name}`]);
    }
    bar.appendChild(this._buildFilterSelect('group', '按会话分组筛选', groupOpts));
    const search = this.el('input', 'dash-filter-search');
    search.type = 'search';
    search.placeholder = '搜索名称 / 周期…';
    search.setAttribute('aria-label', '搜索自动化任务');
    search.dataset.filterKey = 'q';
    search.dataset.focusKey = 'watch-filter:q';
    this.filterSearchEl = search;
    search.value = f.q;
    search.addEventListener('compositionstart', () => { this.filterComposing = true; });
    search.addEventListener('compositionend', () => {
      this.filterComposing = false;
      if (!search.isConnected) {
        return;
      }
      this.automationFilters = { ...this.automationFilters, q: search.value };
      this.syncWatchesFilterChrome();
      if (this.watchListEl) {
        this.renderWatchList(this.watchListEl);
      }
    });
    search.addEventListener('input', () => {
      if (this.filterComposing) {
        return;
      }
      clearTimeout(this.filterSearchTimer);
      this.filterSearchTimer = setTimeout(() => {
        this.filterSearchTimer = null;
        if (!search.isConnected) {
          return;
        }
        this.automationFilters = { ...this.automationFilters, q: search.value };
        this.syncWatchesFilterChrome();
        if (this.watchListEl) {
          this.renderWatchList(this.watchListEl);
        }
      }, 200);
    });
    bar.appendChild(search);
    const isFiltered = f.kind !== 'all' || f.status !== 'active' || f.target !== 'all' || f.group || f.q;
    const clear = this.el('button', `btn sm subtle${isFiltered ? '' : ' hidden'}`, '清空筛选');
    clear.type = 'button';
    clear.onclick = () => {
      this._cancelFilterInput();
      this.watchFilter = 'all';
      this.automationFilters = { kind: 'all', status: 'active', target: 'all', group: '', q: '' };
      this._saveAutomationFilters();
      this.renderBody({ quiet: true });
    };
    this.clearFiltersBtn = clear;
    bar.appendChild(clear);
    const createBtn = this.el('button', 'btn sm primary', '＋ 新建盯盘');
    createBtn.type = 'button';
    createBtn.onclick = () => {
      this.close();
      this.hooks.onNewWatch?.();
    };
    bar.appendChild(createBtn);
    body.appendChild(bar);
    this.watchListEl = this.el('div', 'dash-watch-grid');
    this.renderWatchList(this.watchListEl);
    body.appendChild(this.watchListEl);
  }

  syncWatchesFilterChrome() {
    const f = this.automationFilters;
    if (this.filterKindBtns) {
      const counts = { all: 0, schedule: 0, watch: 0 };
      for (const w of this.watches || []) {
        if (w.state === 'done' && effectiveWatchStatus(w) === 'done') {
          continue;
        }
        counts.all += 1;
        if (w.kind === 'schedule' || w.schedule_id) {
          counts.schedule += 1;
        } else {
          counts.watch += 1;
        }
      }
      for (const [id, label] of [
        ['all', `全部 ${counts.all}`],
        ['schedule', `定时提醒 ${counts.schedule}`],
        ['watch', `盯盘 ${counts.watch}`],
      ]) {
        const btn = this.filterKindBtns[id];
        if (!btn) {
          continue;
        }
        if (btn.textContent !== label) {
          btn.textContent = label;
        }
        btn.classList.toggle('active', f.kind === id);
      }
    }
    if (
      this.filterSearchEl &&
      !this.filterComposing &&
      !this.filterSearchTimer &&
      this.filterSearchEl.value !== (f.q || '')
    ) {
      this.filterSearchEl.value = f.q || '';
    }
    if (this.clearFiltersBtn) {
      const isFiltered =
        f.kind !== 'all' || f.status !== 'active' || f.target !== 'all' || f.group || f.q;
      this.clearFiltersBtn.classList.toggle('hidden', !isFiltered);
    }
  }

  renderWatchList(container) {
    const detailsState = this.snapshotDetails(container);
    container.replaceChildren();
    const list = this.filteredWatches();
    if (!list.length) {
      const hasAny = (this.watches || []).length > 0;
      container.appendChild(
        this.el(
          'div',
          'dash-empty',
          hasAny
            ? '没有符合当前筛选的定时或盯盘，可调整条件或点击「清空筛选」。'
            : '还没有定时或盯盘。点击右上角「＋ 新建盯盘」创建第一个任务。',
        ),
      );
      return;
    }
    for (const w of list) {
      container.appendChild(this.watchCard(w));
    }
    this.restoreDetails(container, detailsState);
  }

  watchCard(w) {
    const wid = String(w.watch_id || '');
    const isSched = w.kind === 'schedule' || Boolean(w.schedule_id);
    const eff = effectiveWatchStatus(w);
    const isOpenLive = ['running', 'queued', 'need_decision', 'active'].includes(eff);
    const card = this.el('article', 'dash-watch-card');
    card.dataset.kind = isSched ? 'schedule' : 'watch';
    card.dataset.watchId = wid;
    const head = this.el('div', 'dash-watch-head');
    const titleWrap = this.el('div', 'dash-watch-title-wrap');
    const st = this.el('span', `dash-state-badge st-${eff}`);
    st.innerHTML = renderWatchStateIcon(eff);
    const effLabel = eff === 'blocked'
      ? '受阻挂起'
      : (STATE_LABELS[eff] && ['running', 'queued', 'failed'].includes(eff)
        ? STATE_LABELS[eff]
        : watchStateLabel(eff));
    st.appendChild(this.el('span', '', effLabel));
    titleWrap.append(st, this.el('span', 'dash-kind-tag', isSched ? '定时提醒' : '盯盘'));
    const exhausted = Boolean(w.budget_exhausted) || (
      !isSched && (
        (Number(w.max_wakes) > 0 && Number(w.wake_count) >= Number(w.max_wakes)) ||
        (Number(w.token_budget) > 0 && Number(w.tokens_used) >= Number(w.token_budget))
      ) && w.state !== 'done'
    );
    if (exhausted) {
      titleWrap.appendChild(this.el('span', 'dash-budget-tag is-exceeded', '预算超支'));
    }
    if (w.group_name) {
      titleWrap.appendChild(this.el('span', 'dash-kind-tag', w.group_name));
    }
    head.append(titleWrap, this.el('div', 'dash-watch-name', w.name || w.watch_id));
    card.appendChild(head);
    if (isSched) {
      const cadence = describeScheduleCadence(w);
      if (cadence) {
        card.appendChild(this.el('p', 'dash-watch-goal mono', cadence));
      }
    } else if (w.goal) {
      card.appendChild(this.el('p', 'dash-watch-goal', w.goal));
    }

    const budgetTxt =
      w.max_wakes > 0
        ? `${w.wake_count || 0}/${w.max_wakes} 次`
        : `${w.wake_count || 0} 次（预算：不限）`;
    const tokTxt =
      w.token_budget > 0
        ? `${formatCompactTokens(w.tokens_used || 0)} / ${formatCompactTokens(w.token_budget)}`
        : `${formatCompactTokens(w.tokens_used || 0)}（预算：不限）`;
    const wakeEl = this.el('span', '', this.wakeLabelFor(w));
    wakeEl.dataset.wakeWatch = wid;
    const meta = this.el('div', 'dash-watch-meta');
    if (!isSched) {
      meta.append(
        this.el('span', '', `唤醒 ${budgetTxt}`),
        this.el('span', '', `Tokens ${tokTxt}`),
      );
    }
    meta.appendChild(wakeEl);
    card.appendChild(meta);

    const receipt = w.last_receipt || {};
    if (!isSched && receipt.wake) {
      const receiptLine = this.el('div', 'dash-watch-receipt');
      const untilTxt = receipt.until_satisfied ? '终止条件已满足' : '继续观察中';
      const parts = [`最近回执 #${receipt.wake}`, untilTxt];
      if (receipt.exit_code !== undefined) {
        parts.push(`exit=${receipt.exit_code}`);
      }
      receiptLine.textContent = parts.join(' · ');
      card.appendChild(receiptLine);
    }

    if (!isSched) {
      const details = this.el('details', 'dash-watch-details');
      details.dataset.dashKey = `watch:${wid}`;
      const summaryEl = this.el('summary', '', '游标 · 工作项 · 长期备注');
      summaryEl.dataset.focusKey = `watch-summary:${wid}`;
      details.appendChild(summaryEl);
      const pre = this.el('pre', 'dash-watch-json');
      const cursor = { ...(w.cursor || {}) };
      delete cursor._poller;
      pre.textContent = JSON.stringify(
        {
          cursor,
          work_keys: w.work_keys || {},
          standing_notes: w.standing_notes || [],
        },
        null,
        2,
      );
      details.appendChild(pre);
      card.appendChild(details);
    }

    const runs = Array.isArray(w.recent_runs) ? w.recent_runs : [];
    const failedRun = runs.find(
      (r) => ['failed', 'blocked', 'interrupted'].includes(r.status),
    );
    const failReason = w.failure_summary || (
      failedRun ? (failedRun.summary || failedRun.title || '') : ''
    );
    if (failReason && (eff === 'failed' || eff === 'blocked' || Number(w.consecutive_failures) > 0 || failedRun)) {
      const failLine = this.el('div', 'dash-watch-failure', `失败原因：${failReason}`);
      failLine.title = failReason;
      card.appendChild(failLine);
    }
    if (runs.length) {
      const runBox = this.el('div', 'dash-watch-runs');
      runBox.appendChild(this.el('div', 'dash-watch-runs-title muted', '最近运行'));
      for (const run of runs.slice(0, 3)) {
        const row = this.el('button', 'dash-watch-run-row');
        row.type = 'button';
        const runSt = run.status || 'done';
        row.append(
          this.el('span', `dash-state-badge st-${runSt}`, STATE_LABELS[runSt] || runSt),
          this.el('span', 'dash-watch-run-title', run.title || run.thread_key),
          this.el('span', 'muted', String(run.created_at || '').slice(5, 16).replace('T', ' ')),
        );
        row.onclick = () => {
          this.close();
          this.hooks.onNavigateThread?.(run.thread_key || w.owner_thread_key, {
            task_id: run.task_id || '',
            specialist: run.specialist || w.specialist || 'main',
          });
        };
        runBox.appendChild(row);
      }
      card.appendChild(runBox);
    }

    const targetRow = this.el('div', 'dash-watch-target-row');
    const targetLabel = this.el('span', 'dash-watch-target-label', '结果投递');
    const targetSel = this.el('select', 'dash-select dash-watch-target');
    targetSel.setAttribute('aria-label', `${w.name || w.watch_id} 投递渠道`);
    const im = this.imStatus;
    const feishuReady = Boolean(im?.enabled && im?.connected && im?.home);
    for (const [val, label] of [
      ['feishu_dm', feishuReady ? '飞书推送' : '飞书推送（暂走 Web）'],
      ['web', '仅 Web'],
    ]) {
      const opt = this.el('option', '', label);
      opt.value = val;
      targetSel.appendChild(opt);
    }
    targetSel.dataset.watchId = wid;
    targetSel.dataset.focusKey = `watch-target:${wid}`;
    targetSel.disabled = this.targetPending.has(wid);
    targetSel.value = watchTargetValue(w);
    const hintEl = this.el('div', 'dash-watch-target-hint muted', this.watchTargetHintText(w));
    hintEl.classList.toggle('hidden', !hintEl.textContent);
    targetSel.onchange = () => {
      void this.changeWatchTarget(w, targetSel, hintEl);
    };
    targetRow.append(targetLabel, targetSel);
    card.append(targetRow, hintEl);

    const actions = this.el('div', 'dash-watch-actions');
    if (w.owner_thread_key) {
      const jump = this.el(
        'button',
        eff === 'need_decision' || eff === 'blocked' ? 'btn sm primary' : 'btn sm subtle',
        eff === 'need_decision' ? '去拍板' : '查看会话',
      );
      jump.type = 'button';
      jump.dataset.focusKey = `watch-action:${wid}:open`;
      jump.onclick = () => {
        this.close();
        this.hooks.onNavigateThread?.(w.owner_thread_key);
      };
      actions.appendChild(jump);
    }
    const mkBtn = (label, action, cls = 'btn sm subtle', extra = {}) => {
      const b = this.el('button', cls, label);
      b.type = 'button';
      b.dataset.watchId = wid;
      b.dataset.watchAction = action;
      b.dataset.focusKey = `watch-action:${wid}:${action}`;
      b.disabled = this.controlPending.has(`${wid}:${action}`);
      b.onclick = () => this.controlWatch(w, action, extra);
      return b;
    };
    if (!isSched && (exhausted || w.state === 'need_decision')) {
      actions.appendChild(
        mkBtn('追加预算继续', 'add_budget', 'btn sm primary', {
          add_wakes: 5,
          add_token_budget: 50000,
        }),
      );
    }
    if (eff !== 'need_decision' && eff !== 'blocked') {
      actions.appendChild(mkBtn('立即跑一轮', 'run_now', 'btn sm primary'));
    }
    if (w.state === 'paused' || w.state === 'failed') {
      actions.appendChild(mkBtn('恢复', 'resume'));
    } else if (w.state !== 'done') {
      actions.appendChild(mkBtn('暂停', 'pause'));
    }
    if (w.state !== 'done') {
      actions.appendChild(mkBtn('结束', 'cancel', 'btn sm subtle danger'));
    } else if (!isOpenLive) {
      const delBtn = this.el('button', 'btn sm subtle danger', '删除');
      delBtn.type = 'button';
      delBtn.dataset.focusKey = `watch-action:${wid}:delete`;
      delBtn.onclick = async () => {
        const confirmFn = this.doc.defaultView?.confirm || globalThis.confirm;
        if (typeof confirmFn === 'function' && !confirmFn(`确认删除「${w.name || wid}」？历史会话仍会保留。`)) {
          return;
        }
        delBtn.disabled = true;
        try {
          const r = await this.hooks.api(`/api/watches/${encodeURIComponent(wid)}`, { method: 'DELETE' });
          if (r?.status === 409) {
            throw new Error('仍有任务在跑，请先暂停或等待任务结束后再删除');
          }
          if (!r || !r.ok) {
            throw new Error(`HTTP ${r?.status || '错误'}`);
          }
          this.watches = this.watches.filter((x) => x.watch_id !== wid);
          this.renderBody({ quiet: true });
          this.hooks.notify?.(`已删除「${w.name || wid}」`);
        } catch (err) {
          this.hooks.notify?.(`删除失败：${err?.message || err}`);
          delBtn.disabled = false;
        }
      };
      actions.appendChild(delBtn);
    }
    card.appendChild(actions);
    const errText = this.watchErrors.get(wid);
    if (errText) {
      const errEl = this.el('div', 'dash-watch-error', errText);
      errEl.setAttribute('role', 'alert');
      card.appendChild(errEl);
    }
    return card;
  }

  async controlWatch(w, action, extra = {}) {
    const watchId = String(w?.watch_id || '');
    const key = `${watchId}:${action}`;
    if (!watchId || this.controlPending.has(key)) {
      return false;
    }
    this.controlPending.add(key);
    this.syncWatchControlButtons(watchId);
    try {
      const r = await this.hooks.api(
        `/api/watches/${encodeURIComponent(watchId)}/control`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ action, ...extra }),
        },
      );
      const data =
        r && typeof r.json === 'function'
          ? await r.json().catch(() => ({}))
          : {};
      if (!r || !r.ok || data?.ok === false) {
        throw new Error(data?.error || `HTTP ${r?.status || '网络错误'}`);
      }
      this.setWatchError(watchId, '');
      if (action === 'add_budget') {
        this.hooks.notify?.(`已为「${w.name || watchId}」追加预算并恢复运行`);
      }
      await this.refresh(true);
      return true;
    } catch (err) {
      const msg = err?.message || String(err);
      this.setWatchError(watchId, `操作失败：${msg}`);
      this.hooks.notify?.(`盯盘「${w?.name || watchId}」操作失败：${msg}`);
      return false;
    } finally {
      this.controlPending.delete(key);
      this.syncWatchControlButtons(watchId);
    }
  }

  syncWatchControlButtons(watchId) {
    const btns = this.watchListEl?.querySelectorAll?.('button') || [];
    for (const b of btns) {
      if (b.dataset?.watchId === watchId && b.dataset?.watchAction) {
        b.disabled = this.controlPending.has(
          `${watchId}:${b.dataset.watchAction}`,
        );
      }
    }
  }

  setWatchError(watchId, message) {
    if (message) {
      this.watchErrors.set(watchId, message);
    } else {
      this.watchErrors.delete(watchId);
    }
    if (this.tab !== 'watches' || !this.watchListEl) {
      return;
    }
    const cards = this.watchListEl.querySelectorAll('.dash-watch-card') || [];
    for (const card of cards) {
      if (card.dataset?.watchId !== watchId) {
        continue;
      }
      let errEl = card.querySelector('.dash-watch-error');
      if (!message) {
        errEl?.remove();
        continue;
      }
      if (!errEl) {
        errEl = this.el('div', 'dash-watch-error');
        errEl.setAttribute('role', 'alert');
        card.appendChild(errEl);
      }
      errEl.textContent = message;
    }
  }

  usageParams(extra = {}) {
    const range = beijingDateRange(this.days);
    const p = new URLSearchParams({
      start: this.usageFilters.day || range.start,
      end: this.usageFilters.day || range.end,
      tz_offset_min: String(TZ_OFFSET_MIN),
    });
    for (const key of ['models', 'specialists', 'workspaces', 'purposes']) {
      const vals = this.usageFilters[key] || [];
      if (vals.length) {
        p.set(key, vals.join(','));
      }
    }
    if (this.usageFilters.status && this.usageFilters.status !== 'all') {
      p.set('status', this.usageFilters.status);
    }
    for (const [k, v] of Object.entries(extra)) {
      p.set(k, String(v));
    }
    return p;
  }

  viewKey() {
    const f = this.automationFilters || {};
    return [
      this.isMobileView() ? 'm' : 'd',
      this.tab,
      this.days,
      f.kind || '',
      f.status || '',
      f.target || '',
      f.group || '',
      this.memorySel.kind,
      this.memorySel.key,
    ].join(':');
  }

  usageFilterSig() {
    return JSON.stringify([
      this.usageFilters,
      this.usageStackBy,
      this.usageSort,
    ]);
  }

  async loadUsageData({ quiet = false } = {}) {
    if (this.usageLoading) {
      this._usagePending = true;
      return;
    }
    this.usageLoading = true;
    const seq = ++this._usageSeq;
    const sig = this.usageFilterSig();
    try {
      const [uRes, tRes] = await Promise.all([
        this.hooks.api(
          `/api/dashboard/usage?${this.usageParams({ group_by: `${this.usageStackBy},model,specialist,workspace,purpose` }).toString()}`,
        ),
        this.hooks.api(
          `/api/dashboard/usage/tasks?${this.usageParams({ sort: this.usageSort, limit: 50 }).toString()}`,
        ),
      ]);
      if (!uRes?.ok || !tRes?.ok) {
        return;
      }
      const [uData, tData] = await Promise.all([uRes.json(), tRes.json()]);
      if (seq !== this._usageSeq || sig !== this.usageFilterSig()) {
        return;
      }
      this.usageData = uData || null;
      this.usageTasks = tData || null;
      if (this.tab === 'specialists' && this.opened) {
        this.renderBody({ quiet });
      }
    } catch {
      // Keep legacy specialist cards as fallback when usage endpoint is unavailable.
    } finally {
      this.usageLoading = false;
      if (this._usagePending || sig !== this.usageFilterSig()) {
        this._usagePending = false;
        void this.loadUsageData({ quiet: true });
      }
    }
  }

  usageOptions() {
    const r = this.usageData?.rankings || {};
    const pick = (rows, key) => (Array.isArray(rows) ? rows : []).map((x) => String(x[key] || '')).filter(Boolean);
    const uniq = (arr) => [...new Set(arr.filter((x) => x !== '' && x !== null && x !== undefined))];
    const specs = uniq([
      ...(this.data?.specialists || []).map((s) => s.specialist),
      ...pick(r.specialists || r.by_specialist, 'specialist'),
      ...(this.usageFilters.specialists || []),
    ]);
    const wsRows = Array.isArray(r.workspaces || r.by_workspace)
      ? (r.workspaces || r.by_workspace)
      : [];
    const workspaces = uniq([
      ...(this.data?.overview?.workspaces || []),
      ...wsRows.map((x) => (x.unlinked || !x.workspace ? 'local' : String(x.workspace))),
      ...(this.usageFilters.workspaces || []),
    ]);
    return {
      models: uniq([...pick(r.models || r.by_model, 'model_id'), ...(this.usageFilters.models || [])]),
      specialists: specs,
      workspaces,
      purposes: uniq(['inference', 'compact', 'btw', 'dreaming', ...pick(r.purposes || r.by_purpose, 'purpose')]),
    };
  }

  toggleUsageFilter(key, value) {
    const cur = new Set(this.usageFilters[key] || []);
    if (cur.has(value)) {
      cur.delete(value);
    } else {
      cur.add(value);
    }
    this.usageFilters = { ...this.usageFilters, [key]: [...cur] };
    void this.loadUsageData({ quiet: true });
    if (this.tab === 'specialists') {
      this.renderBody({ quiet: true });
    }
  }

  _multiFilter(key, label, options) {
    const selected = this.usageFilters[key] || [];
    const det = this.el('details', 'dash-multi');
    det.dataset.detailKey = `usage-filter-${key}`;
    det.appendChild(
      this.el('summary', 'dash-multi-summary', selected.length ? `${label} (${selected.length})` : `${label}：全部`),
    );
    const pop = this.el('div', 'dash-multi-pop');
    if (!options.length) {
      pop.appendChild(this.el('div', 'muted', '暂无可选项'));
    }
    for (const val of options) {
      const row = this.el('label', 'dash-multi-opt');
      const cb = this.el('input');
      cb.type = 'checkbox';
      cb.checked = selected.includes(val);
      cb.dataset.usageFilter = key;
      cb.dataset.value = val;
      cb.onchange = () => this.toggleUsageFilter(key, val);
      const txt = this.el('span', 'dash-multi-text', val || '(未关联)');
      txt.title = val;
      row.append(cb, txt);
      pop.appendChild(row);
    }
    det.appendChild(pop);
    return det;
  }

  async openUsageTrace(item) {
    const key = item.task_id || item.thread_key || '';
    if (this.traceTask && (this.traceTask.task_id || this.traceTask.thread_key) === key) {
      this.traceTask = null;
      this.traceData = null;
      this.renderBody({ quiet: true });
      return;
    }
    this.traceTask = item;
    this.traceData = null;
    this.traceLoading = true;
    this.renderBody({ quiet: true });
    try {
      const q = item.task_id
        ? `task_id=${encodeURIComponent(item.task_id)}`
        : `thread_key=${encodeURIComponent(item.thread_key || '')}`;
      const r = await this.hooks.api(`/api/dashboard/usage/trace?${q}&limit=100`);
      if (r?.ok) {
        this.traceData = await r.json();
      }
    } catch {
      this.traceData = { items: [], error: true };
    } finally {
      this.traceLoading = false;
      if (this.tab === 'specialists' && this.traceTask === item && this.opened) {
        this.renderBody({ quiet: true });
      }
    }
  }

  bindStackedChartHover(wrap, tooltip) {
    const metric = this.usageMetric;
    const stackBy = this.usageStackBy;
    const rows = this.usageData?.series || [];
    const show = (hit) => {
      const idx = Number(hit?.dataset?.idx);
      const row = rows[idx];
      if (!row) {
        return;
      }
      tooltip.replaceChildren();
      tooltip.appendChild(
        this.el('div', 'dash-tip-title', `${row.day} · ${USAGE_METRICS.find((m) => m.id === metric)?.label || metric}`),
      );
      const items = stackedBreakdown(row, metric, stackBy);
      if (!items.length) {
        tooltip.appendChild(this.el('div', 'dash-tip-row muted', '当日暂无用量'));
      }
      for (const item of items.slice(0, 10)) {
        const cached = metric === 'tokens' && item.bucket?.cached_tokens
          ? ` (缓存 ${formatCompactTokens(item.bucket.cached_tokens)})`
          : '';
        tooltip.appendChild(
          this.el('div', 'dash-tip-row', `${item.key}  ${formatMetricValue(item.value, metric)}${cached}`),
        );
      }
      tooltip.appendChild(
        this.el('div', 'dash-tip-row muted', '点击筛选当日 Top 任务'),
      );
      tooltip.classList.remove('hidden');
      const wrapW = wrap.clientWidth || 640;
      const left = Math.max(8, Math.min(wrapW - 230, ((idx + 0.5) / Math.max(1, rows.length)) * wrapW));
      tooltip.style.left = `${Math.round(left)}px`;
      tooltip.style.top = '10px';
    };
    const hide = () => tooltip.classList.add('hidden');
    wrap.addEventListener('mousemove', (ev) => {
      const hit = ev.target?.closest?.('.dash-stack-hit');
      if (hit) {
        show(hit);
      }
    });
    wrap.addEventListener('focusin', (ev) => {
      const hit = ev.target?.closest?.('.dash-stack-hit');
      if (hit) {
        show(hit);
      }
    });
    wrap.addEventListener('mouseleave', hide);
    wrap.addEventListener('focusout', hide);
    const pickDay = (ev) => {
      const hit = ev.target?.closest?.('.dash-stack-hit');
      const day = hit?.dataset?.day || '';
      if (!day) {
        return;
      }
      ev.preventDefault?.();
      this.usageFilters = {
        ...this.usageFilters,
        day: this.usageFilters.day === day ? '' : day,
      };
      void this.loadUsageData({ quiet: true });
    };
    wrap.addEventListener('click', pickDay);
    wrap.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter' || ev.key === ' ') {
        pickDay(ev);
      }
    });
  }

  renderTraceDrawer() {
    const t = this.traceTask;
    if (!t) {
      return null;
    }
    const box = this.el('div', 'dash-trace-drawer');
    const head = this.el('div', 'dash-trace-head');
    const title = this.el('strong', 'dash-trace-title', cleanTaskTitle(t.title) || t.task_id || '任务 Trace');
    title.title = t.title || '';
    const actions = this.el('div', 'dash-trace-actions');
    if (t.thread_key) {
      const jump = this.el('button', 'btn sm primary', '打开会话定位');
      jump.type = 'button';
      jump.onclick = () => this.navigateToTask(t);
      actions.appendChild(jump);
    }
    const closeBtn = this.el('button', 'btn sm subtle', '收起');
    closeBtn.type = 'button';
    closeBtn.onclick = () => {
      this.traceTask = null;
      this.traceData = null;
      this.renderBody({ quiet: true });
    };
    actions.appendChild(closeBtn);
    head.append(title, actions);
    box.appendChild(head);
    if (this.traceLoading) {
      box.appendChild(this.el('div', 'dash-empty sm', '正在加载调用瀑布…'));
      return box;
    }
    const items = this.traceData?.items || [];
    if (!items.length) {
      box.appendChild(this.el('div', 'dash-empty sm', '该任务暂无关联的模型调用明细'));
      return box;
    }
    const maxLat = Math.max(1, ...items.map((x) => Number(x.latency_ms) || 0));
    const wf = this.el('div', 'dash-waterfall');
    for (const call of items) {
      const row = this.el('div', `dash-wf-row${call.status === 'error' ? ' is-error' : ''}`);
      const label = this.el('div', 'dash-wf-label');
      label.append(
        this.el('span', 'dash-wf-model', call.model_id || '-'),
        this.el('span', 'muted', `${call.purpose || 'inference'} · ${formatTaskTime(call.created_at)}`),
      );
      const track = this.el('div', 'dash-wf-track');
      const lat = Number(call.latency_ms) || 0;
      const ttft = Math.min(lat, Number(call.ttft_ms) || 0);
      const bar = this.el('div', `dash-wf-bar${call.status === 'error' ? ' is-error' : ''}`);
      bar.style.width = `${Math.max(2, (lat / maxLat) * 100)}%`;
      track.appendChild(bar);
      if (ttft > 0) {
        const mark = this.el('div', 'dash-wf-ttft');
        mark.style.left = `${Math.min(99, (ttft / maxLat) * 100)}%`;
        mark.title = `TTFT ${Math.round(ttft)}ms`;
        track.appendChild(mark);
      }
      const errText = call.status === 'error'
        ? ` · 错误:${call.error_kind || 'error'}`
        : '';
      const metrics = this.el(
        'div',
        `dash-wf-metrics${call.status === 'error' ? ' st-failed' : ''}`,
        `TTFT ${call.ttft_ms ? `${Math.round(call.ttft_ms)}ms` : '-'} · ` +
          `总耗时 ${formatMetricValue(lat, 'latency')} · ` +
          `${formatCompactTokens((call.input_tokens || 0) + (call.output_tokens || 0))} tok · ` +
          `${formatUsd(call.est_cost_usd)}${errText}`,
      );
      row.append(label, track, metrics);
      wf.appendChild(row);
    }
    box.appendChild(wf);
    return box;
  }

  renderSpecialistsTab(body) {
    const opts = this.usageOptions();
    const f = this.usageFilters;
    const filterCard = this.el('section', 'dash-card dash-usage-filter-card');
    const bar = this.el('div', 'dash-filter-bar dash-usage-filters');
    const metricSeg = this.el('div', 'dash-seg');
    for (const m of USAGE_METRICS) {
      const btn = this.el('button', `dash-seg-btn${this.usageMetric === m.id ? ' active' : ''}`, m.label);
      btn.type = 'button';
      btn.onclick = () => {
        this.usageMetric = m.id;
        this.renderBody({ quiet: true });
      };
      metricSeg.appendChild(btn);
    }
    bar.appendChild(metricSeg);
    const stackSeg = this.el('div', 'dash-seg');
    for (const [id, label] of [['model', '按模型'], ['specialist', '按分身']]) {
      const btn = this.el('button', `dash-seg-btn${this.usageStackBy === id ? ' active' : ''}`, label);
      btn.type = 'button';
      btn.onclick = () => {
        if (this.usageStackBy !== id) {
          this.usageStackBy = id;
          void this.loadUsageData({ quiet: true });
          this.renderBody({ quiet: true });
        }
      };
      stackSeg.appendChild(btn);
    }
    bar.appendChild(stackSeg);
    bar.append(
      this._multiFilter('models', '模型', opts.models),
      this._multiFilter('specialists', '分身', opts.specialists),
      this._multiFilter('workspaces', '工作区', opts.workspaces),
      this._multiFilter('purposes', '用途', opts.purposes),
    );
    const statusSel = this.el('select', 'dash-select');
    statusSel.setAttribute('aria-label', '按调用状态筛选');
    for (const [v, label] of [['all', '状态：全部'], ['success', '仅成功'], ['error', '仅报错']]) {
      const o = this.el('option', '', label);
      o.value = v;
      statusSel.appendChild(o);
    }
    statusSel.value = f.status;
    statusSel.onchange = () => {
      this.usageFilters = { ...f, status: statusSel.value };
      void this.loadUsageData({ quiet: true });
    };
    bar.appendChild(statusSel);
    if (f.day) {
      const dayChip = this.el('button', 'btn sm subtle', `日期 ${f.day} ×`);
      dayChip.type = 'button';
      dayChip.onclick = () => {
        this.usageFilters = { ...f, day: '' };
        void this.loadUsageData({ quiet: true });
      };
      bar.appendChild(dayChip);
    }
    const hasFilter = f.models.length || f.specialists.length || f.workspaces.length ||
      f.purposes.length || f.status !== 'all' || f.day;
    if (hasFilter) {
      const clear = this.el('button', 'btn sm subtle', '清空筛选');
      clear.type = 'button';
      clear.onclick = () => {
        this.usageFilters = {
          models: [], specialists: [], workspaces: [], purposes: [], status: 'all', day: '',
        };
        void this.loadUsageData({ quiet: true });
      };
      bar.appendChild(clear);
    }
    filterCard.appendChild(bar);
    body.appendChild(filterCard);

    if (this.usageData) {
      const totals = this.usageData.totals || {};
      const range = beijingDateRange(this.days);
      const chartCard = this.sectionCard(
        `用量分布 · 北京时间 ${f.day || `${range.start} ~ ${range.end}`}`,
        '悬停查看完整拆分 · 点击柱子联动下方任务表',
      );
      const totStrip = this.el('div', 'dash-usage-totals');
      totStrip.append(
        this.el('span', '', `花费 ${formatUsd(totals.est_cost_usd)}`),
        this.el('span', '', `Tokens ${formatCompactTokens(totals.total_tokens)} (缓存 ${formatCompactTokens(totals.cached_tokens)})`),
        this.el('span', '', `调用 ${totals.total_calls || 0} 次`),
        this.el('span', (totals.error_calls || 0) > 0 ? 'st-failed' : '', `报错 ${totals.error_calls || 0} 次`),
        this.el('span', '', `延迟 P50 ${formatMetricValue(totals.latency_p50, 'latency')} / P95 ${formatMetricValue(totals.latency_p95, 'latency')}`),
      );
      chartCard.appendChild(totStrip);
      const wrap = this.el('div', 'dash-chart-wrap dash-stack-wrap');
      wrap.innerHTML = renderStackedUsageChart(this.usageData.series || [], {
        metric: this.usageMetric,
        stackBy: this.usageStackBy,
        selectedDay: f.day,
      });
      const tooltip = this.el('div', 'dash-tooltip hidden');
      wrap.appendChild(tooltip);
      this.bindStackedChartHover(wrap, tooltip);
      chartCard.appendChild(wrap);
      body.appendChild(chartCard);

      const rankCard = this.sectionCard('维度排行', '点击卡片快速筛选 / 取消筛选');
      const grid = this.el('div', 'dash-spec-grid dash-rank-grid');
      const bySpec = this.usageData.rankings?.specialists || this.usageData.rankings?.by_specialist || [];
      const byModel = this.usageData.rankings?.models || this.usageData.rankings?.by_model || [];
      const entries = this.usageStackBy === 'specialist'
        ? bySpec.map((x) => ({ name: x.specialist, key: 'specialists', val: x.specialist, bucket: x }))
        : byModel.map((x) => ({ name: x.model_id, key: 'models', val: x.model_id, sub: x.provider_name || '', bucket: x }));
      if (!entries.length) {
        grid.appendChild(this.el('div', 'dash-empty sm', '当前筛选条件下暂无用量记录'));
      }
      entries.slice(0, 10).forEach((e) => {
        const active = (f[e.key] || []).includes(e.val);
        const card = this.el('button', `dash-spec-card dash-rank-card${active ? ' is-active' : ''}`);
        card.type = 'button';
        const head = this.el('div', 'dash-spec-head');
        const idWrap = this.el('div', 'dash-spec-id');
        if (e.key === 'specialists') {
          const av = this.el('span', 'dash-spec-avatar');
          av.innerHTML = renderSpecialistAvatar(e.val);
          idWrap.appendChild(av);
        }
        const names = this.el('div', 'dash-rank-names');
        const nameEl = this.el('div', 'dash-spec-name', e.name);
        nameEl.title = e.name;
        names.appendChild(nameEl);
        names.appendChild(
          this.el('div', 'dash-spec-role', e.sub || SPEC_META[e.val]?.role || ''),
        );
        idWrap.appendChild(names);
        head.appendChild(idWrap);
        card.appendChild(head);
        const mid = this.el('div', 'dash-spec-mid');
        const tokCol = this.el('div', '');
        tokCol.appendChild(
          this.el('div', 'dash-spec-tokens', formatMetricValue(
            this.usageMetric === 'cost'
              ? e.bucket.est_cost_usd
              : this.usageMetric === 'tokens'
                ? e.bucket.total_tokens
                : this.usageMetric === 'calls'
                  ? e.bucket.total_calls
                  : this.usageMetric === 'latency'
                    ? e.bucket.latency_p50
                    : (e.bucket.error_rate || 0) * 100,
            this.usageMetric,
          )),
        );
        tokCol.appendChild(
          this.el('div', 'dash-spec-cost', `${formatUsd(e.bucket.est_cost_usd)} · ${formatCompactTokens(e.bucket.total_tokens)} tok`),
        );
        mid.appendChild(tokCol);
        card.appendChild(mid);
        const counts = this.el('div', 'dash-spec-counts');
        counts.append(
          this.el('span', '', `调用 ${e.bucket.total_calls || 0}`),
          this.el('span', (e.bucket.error_calls || 0) > 0 ? 'st-failed' : '', `报错 ${e.bucket.error_calls || 0}`),
          this.el('span', '', `P50 ${formatMetricValue(e.bucket.latency_p50, 'latency')}`),
        );
        card.appendChild(counts);
        card.onclick = () => this.toggleUsageFilter(e.key, e.val);
        grid.appendChild(card);
      });
      rankCard.appendChild(grid);
      body.appendChild(rankCard);

      const unlinkedCost = Math.max(
        Number(totals.unlinked_cost) || 0,
        Number(this.usageTasks?.unlinked_cost) || 0,
      );
      const unlinkedTok = Math.max(
        Number(totals.unlinked_tokens) || 0,
        Number(this.usageTasks?.unlinked_tokens) || 0,
      );
      if (unlinkedCost > 0 || unlinkedTok > 0) {
        const note = this.el(
          'div',
          'dash-unlinked-note',
          `历史未关联明细：${formatUsd(unlinkedCost)} · ${formatCompactTokens(unlinkedTok)} Tokens` +
            '（早期记录未绑定模型/分身/会话，不计入上方维度排行）',
        );
        body.appendChild(note);
      }

      const sortLabel = this.usageSort === 'cost' ? '按花费排序 · 点击切换 Tokens' : '按 Tokens 排序 · 点击切换花费';
      const tasksCard = this.sectionCard(
        `Top 50 任务明细${f.day ? ` (${f.day})` : ''}`,
        '点击任务行展开调用瀑布 Trace',
      );
      const sortBtn = this.el('button', 'btn subtle sm', sortLabel);
      sortBtn.type = 'button';
      sortBtn.onclick = () => {
        this.usageSort = this.usageSort === 'cost' ? 'tokens' : 'cost';
        void this.loadUsageData({ quiet: true });
      };
      tasksCard.querySelector('.dash-card-head')?.appendChild(sortBtn);
      const tasks = this.usageTasks?.items || [];
      if (!tasks.length) {
        tasksCard.appendChild(this.el('div', 'dash-empty sm', '当前条件下暂无可关联的任务用量'));
      } else {
        const tbl = this.el('div', 'dash-usage-table');
        for (const t of tasks) {
          const isOpen = this.traceTask &&
            (this.traceTask.task_id || this.traceTask.thread_key) === (t.task_id || t.thread_key);
          const row = this.el('button', `dash-usage-row${isOpen ? ' is-open' : ''}`);
          row.type = 'button';
          const titleText = cleanTaskTitle(t.title) || t.task_id || '未关联会话';
          const titleEl = this.el('div', 'dash-usage-title', titleText);
          titleEl.title = titleText;
          const meta = this.el(
            'div',
            'dash-usage-meta',
            `${t.specialist || '-'} · ${t.workspace || 'local'} · ` +
              `调用 ${t.calls || 0}${(t.error_calls || 0) > 0 ? ` · 报错 ${t.error_calls}` : ''} · ` +
              `TTFT ${t.avg_ttft_ms ? `${Math.round(t.avg_ttft_ms)}ms` : '-'}`,
          );
          const main = this.el('div', 'dash-usage-main');
          main.append(titleEl, meta);
          const nums = this.el('div', 'dash-usage-nums');
          nums.append(
            this.el('span', 'dash-usage-cost', formatUsd(t.est_cost_usd)),
            this.el('span', 'muted', `${formatCompactTokens(t.total_tokens)} tok`),
          );
          row.append(main, nums, this.el('span', 'dash-task-chevron', isOpen ? '▾' : '›'));
          row.onclick = () => {
            void this.openUsageTrace(t);
          };
          tbl.appendChild(row);
          if (isOpen) {
            const drawer = this.renderTraceDrawer();
            if (drawer) {
              tbl.appendChild(drawer);
            }
          }
        }
        tasksCard.appendChild(tbl);
      }
      body.appendChild(tasksCard);
      return;
    }

    if (this.usageLoading) {
      body.appendChild(this.el('div', 'dash-empty', '正在加载多维用量与成本…'));
    }
    const specs = this.data.specialists || [];
    const grid = this.el('div', 'dash-spec-grid');
    specs.forEach((s) => {
      const meta = SPEC_META[s.specialist] || { role: '', tone: 'accent' };
      const card = this.el('article', 'dash-spec-card');
      const head = this.el('div', 'dash-spec-head');
      const idWrap = this.el('div', 'dash-spec-id');
      const av = this.el('span', 'dash-spec-avatar');
      av.innerHTML = renderSpecialistAvatar(s.specialist);
      const names = this.el('div', '');
      names.appendChild(this.el('div', 'dash-spec-name', s.specialist));
      names.appendChild(this.el('div', 'dash-spec-role', meta.role));
      idWrap.append(av, names);
      const ring = this.el('span', 'dash-spec-ring');
      ring.innerHTML = renderCompletionRing(s.tasks_done, s.tasks_total);
      head.append(idWrap, ring);
      card.appendChild(head);

      const mid = this.el('div', 'dash-spec-mid');
      const tokCol = this.el('div', '');
      const totalTok = (s.input_tokens || 0) + (s.output_tokens || 0);
      tokCol.appendChild(this.el('div', 'dash-spec-tokens', formatCompactTokens(totalTok)));
      tokCol.appendChild(this.el('div', 'dash-spec-cost', `${formatUsd(s.est_cost_usd)} · Tokens`));
      const spark = this.el('span', 'dash-spec-spark');
      spark.innerHTML = renderSparkline(s.daily_tokens || [], meta.tone);
      mid.append(tokCol, spark);
      card.appendChild(mid);

      const counts = this.el('div', 'dash-spec-counts');
      counts.append(
        this.el('span', '', `完成 ${s.tasks_done || 0}`),
        this.el('span', '', `运行 ${s.tasks_running || 0}`),
        this.el('span', '', `失败 ${s.tasks_failed || 0}`),
      );
      card.appendChild(counts);
      grid.appendChild(card);
    });
    body.appendChild(grid);

    const tracesCard = this.sectionCard('最近任务与 Traces', '点击跳转到对应会话');
    const list = this.el('div', 'dash-compact-list');
    const allRecent = specs
      .flatMap((s) => s.recent_tasks || [])
      .sort((a, b) => String(b.created_at).localeCompare(String(a.created_at)));
    if (!allRecent.length) {
      list.appendChild(this.el('div', 'dash-empty sm', '暂无任务记录'));
    } else {
      allRecent.forEach((t) => list.appendChild(this.taskRow(t)));
    }
    tracesCard.appendChild(list);
    body.appendChild(tracesCard);
  }

  memoryItems() {
    const mem = this.data.memory || {};
    const items = [
      { kind: 'global', key: 'MEMORY.md', title: '全局记忆', sub: 'MEMORY.md · 所有分身共享', content: mem.global_memory || '' },
    ];
    (mem.domains || []).forEach((d) => {
      items.push({
        kind: 'domain',
        key: d.slug,
        title: d.title || d.slug,
        sub: `domains/${d.slug}.md`,
        content: d.content || '',
        redirect: '',
      });
    });
    (mem.topics || []).forEach((t) => {
      items.push({
        kind: 'topic',
        key: t.slug,
        title: t.title || t.slug,
        sub: t.redirect ? `topics/${t.slug}.md → ${t.redirect}` : `topics/${t.slug}.md`,
        content: t.content || '',
        redirect: t.redirect || '',
      });
    });
    if (mem.activity_log) {
      items.push({
        kind: 'log',
        key: 'log.md',
        title: '活动日志',
        sub: 'log.md',
        content: mem.activity_log,
      });
    }
    return items;
  }

  async ensureDreamingLoaded({ quiet = false } = {}) {
    if (this.dreamingLoading || (this.dreaming && quiet)) {
      return;
    }
    this.dreamingLoading = true;
    try {
      const res = await this.hooks.api('/api/dashboard/dreaming?limit=20');
      if (res?.ok) {
        const payload = await res.json();
        if (payload && (Array.isArray(payload.runs) || payload.status)) {
          this.dreaming = payload;
        }
      }
      if (this.opened && (this.tab === 'memory' || this.tab === 'overview')) {
        this.renderBody({ quiet: true });
      }
    } catch {
      // Optional Dreaming endpoint; ignore failures on older mocks.
    } finally {
      this.dreamingLoading = false;
    }
  }

  switchMemoryView(view) {
    if (!MEMORY_VIEWS.some((v) => v.id === view)) {
      return;
    }
    this.memoryView = view;
    this.renderBody({ quiet: true });
    if (view !== 'library' && !this.dreaming) {
      void this.ensureDreamingLoaded();
    }
  }

  async loadDreamingDiff(run) {
    const runId = String(run?.run_id || '');
    if (!runId) {
      return;
    }
    const existing = this.dreamingDiffs.get(runId);
    if (existing && !existing.loading) {
      if (existing.open) {
        this.dreamingDiffs.set(runId, { ...existing, open: false });
        this.renderBody({ quiet: true });
        return;
      }
      this.dreamingDiffs.set(runId, { ...existing, open: true });
      this.renderBody({ quiet: true });
      return;
    }
    this.dreamingDiffs.set(runId, { loading: true, open: true, patch: '' });
    this.renderBody({ quiet: true });
    try {
      const q = run.memory_commit_sha
        ? `commit=${encodeURIComponent(run.memory_commit_sha)}`
        : `run_id=${encodeURIComponent(runId)}`;
      const r = await this.hooks.api(`/api/dashboard/dreaming/diff?${q}`);
      const data = r?.ok ? await r.json() : { patch: '', error: true };
      this.dreamingDiffs.set(runId, {
        loading: false,
        open: true,
        patch: data?.patch || '',
        truncated: Boolean(data?.truncated),
      });
    } catch {
      this.dreamingDiffs.set(runId, {
        loading: false,
        open: true,
        patch: '',
        error: true,
      });
    }
    if (this.tab === 'memory' && this.opened) {
      this.renderBody({ quiet: true });
    }
  }

  renderMemoryStatusBar() {
    const st = this.dreaming?.status || {};
    const l0Bytes = st.l0_bytes !== undefined
      ? Number(st.l0_bytes) || 0
      : new TextEncoder().encode(this.data?.memory?.global_memory || '').length;
    const budget = Number(st.l0_budget_bytes) || L0_BUDGET_BYTES;
    const ratio = budget > 0 ? l0Bytes / budget : 0;
    const card = this.el('section', 'dash-card dash-mem-status-card');
    const top = this.el('div', 'dash-mem-status-top');
    const seg = this.el('div', 'dash-seg');
    for (const v of MEMORY_VIEWS) {
      const btn = this.el(
        'button',
        `dash-seg-btn${this.memoryView === v.id ? ' active' : ''}`,
        v.label,
      );
      btn.type = 'button';
      btn.dataset.memView = v.id;
      btn.onclick = () => this.switchMemoryView(v.id);
      seg.appendChild(btn);
    }
    const modelBox = this.el('div', 'dash-mem-model-status');
    const modelText = st.model_id
      ? `记忆模型：${st.active_alias || 'default'} (${st.model_id})`
      : '记忆模型：默认（读取中）';
    modelBox.append(
      this.el('span', 'dash-mem-model-text', modelText),
      this.el(
        'span',
        `dash-budget-tag${st.usable === false ? ' is-exceeded' : ' is-ok'}`,
        st.hot_reload === false ? '需重启' : '热生效',
      ),
    );
    const cfgBtn = this.el('button', 'btn subtle sm', '配置记忆模型');
    cfgBtn.type = 'button';
    cfgBtn.onclick = () => this.hooks.onOpenModelSettings?.();
    modelBox.appendChild(cfgBtn);
    top.append(seg, modelBox);
    card.appendChild(top);

    const meterRow = this.el('div', 'dash-l0-meter');
    const meterHead = this.el('div', 'dash-l0-head');
    meterHead.append(
      this.el('span', '', `L0 索引水位：${l0Bytes} / ${budget} B`),
      this.el('span', 'muted', `${st.domain_count ?? (this.data?.memory?.domains || []).length} 个领域 · ${st.atom_count ?? '-'} 条原子`),
    );
    const track = this.el('div', 'dash-budget-bar dash-l0-bar');
    const fill = this.el(
      'div',
      `dash-budget-fill${ratio >= 1 ? ' is-exceeded' : ratio >= 0.85 ? ' is-warn' : ''}`,
    );
    fill.style.width = `${Math.min(100, Math.max(0, ratio * 100))}%`;
    track.appendChild(fill);
    meterRow.append(meterHead, track);
    card.appendChild(meterRow);
    return card;
  }

  renderDiffBlock(patch, truncated) {
    const wrap = this.el('div', 'dash-diff-block');
    if (truncated) {
      wrap.appendChild(
        this.el('div', 'dash-empty sm', 'Diff 较长已截断，完整内容请查看记忆 Git 仓库。'),
      );
    }
    if (!patch) {
      wrap.appendChild(this.el('div', 'dash-empty sm', '该批次无记忆文件变更或暂无对应提交'));
      return wrap;
    }
    const pre = this.el('pre', 'dash-diff-pre');
    for (const line of String(patch).split('\n')) {
      let cls = 'dash-diff-line';
      if (line.startsWith('+++') || line.startsWith('---')) {
        cls += ' diff-meta';
      } else if (line.startsWith('@@')) {
        cls += ' diff-hunk';
      } else if (line.startsWith('+')) {
        cls += ' diff-add';
      } else if (line.startsWith('-')) {
        cls += ' diff-del';
      }
      pre.appendChild(this.el('span', cls, line + '\n'));
    }
    wrap.appendChild(pre);
    return wrap;
  }

  renderDreamingRuns(host) {
    const card = this.sectionCard('Dreaming 记录', '按批次查看新增 / 更新 / 归档与 Diff');
    if (this.dreamingLoading && !this.dreaming) {
      card.appendChild(this.el('div', 'dash-empty sm', '正在加载 Dreaming 记录…'));
      host.appendChild(card);
      return;
    }
    const runs = this.dreaming?.runs || [];
    if (!runs.length) {
      card.appendChild(this.el('div', 'dash-empty', '暂无 Dreaming 记忆整理记录'));
      host.appendChild(card);
      return;
    }
    for (const run of runs) {
      const rowCard = this.el('article', 'dash-dream-run');
      const head = this.el('div', 'dash-dream-run-head');
      const stKey = run.status === 'ok' ? 'done' : (run.status || 'done');
      const left = this.el('div', 'dash-dream-run-meta');
      left.append(
        this.el('span', `dash-state-badge st-${stKey}`, run.status || 'done'),
        this.el('strong', '', run.model_id || '-'),
        this.el('span', 'muted', formatTaskTime(run.started_at)),
        this.el('span', 'muted', `扫描 ${run.threads_scanned || 0} 会话`),
      );
      const diffState = this.dreamingDiffs.get(String(run.run_id || ''));
      const diffBtn = this.el(
        'button',
        'btn subtle sm',
        diffState?.loading ? '加载中…' : (diffState?.open ? '收起 Diff' : '查看 Diff'),
      );
      diffBtn.type = 'button';
      diffBtn.disabled = Boolean(diffState?.loading);
      diffBtn.onclick = () => {
        void this.loadDreamingDiff(run);
      };
      head.append(left, diffBtn);
      rowCard.appendChild(head);
      const stats = this.el('div', 'dash-dreaming-stats');
      stats.append(
        this.el('span', 'diff-add', `+${run.added_count || 0} 新增`),
        this.el('span', '', `~${run.updated_count || 0} 更新`),
        this.el('span', '', `⇄${run.superseded_count || 0} 替代`),
        this.el('span', 'diff-del', `-${run.archived_count || 0} 归档`),
        this.el('span', 'muted', `准入拦截 ${run.gate0_skipped || 0}`),
        this.el('span', 'muted', `${formatUsd(run.est_cost_usd || 0)} · ${formatDuration((run.latency_ms || 0) / 1000)}`),
      );
      rowCard.appendChild(stats);
      if (run.error) {
        rowCard.appendChild(this.el('div', 'dash-watch-failure', run.error));
      }
      if (diffState?.open && !diffState.loading) {
        rowCard.appendChild(this.renderDiffBlock(diffState.patch, diffState.truncated));
      }
      card.appendChild(rowCard);
    }
    host.appendChild(card);
  }

  renderDreamingConflicts(host) {
    const card = this.sectionCard('拦截与冲突', '准入守卫拦截、补丁拒写与终局冲突 Lint');
    const runs = this.dreaming?.runs || [];
    const conflicts = this.dreaming?.conflicts || [];
    const rejected = [];
    for (const r of runs) {
      for (const reason of r.rejected_reasons || []) {
        rejected.push({ run_id: r.run_id, at: r.started_at, reason });
      }
    }
    if (!conflicts.length && !rejected.length && !(runs.some((r) => (r.conflict_count || 0) > 0))) {
      card.appendChild(
        this.el(
          'div',
          'dash-empty sm',
          this.dreaming ? '暂无拦截或冲突记录' : '正在加载拦截与冲突记录…',
        ),
      );
      host.appendChild(card);
      return;
    }
    if (conflicts.length) {
      const sec = this.el('div', 'dash-conflict-sec');
      sec.appendChild(this.el('div', 'dash-action-group-title', `终局冲突 Lint (${conflicts.length})`));
      for (const line of conflicts) {
        sec.appendChild(this.el('div', 'dash-conflict-line', line));
      }
      card.appendChild(sec);
    }
    if (rejected.length) {
      const sec = this.el('div', 'dash-conflict-sec');
      sec.appendChild(this.el('div', 'dash-action-group-title', `守卫拒写 (${rejected.length})`));
      for (const item of rejected.slice(0, 50)) {
        sec.appendChild(
          this.el('div', 'dash-conflict-line', `${formatTaskTime(item.at)} · ${item.reason}`),
        );
      }
      card.appendChild(sec);
    }
    host.appendChild(card);
  }

  skillProposalAction(p, label, cls, path, body = {}, confirmMsg = '') {
    const btn = this.el('button', cls, label);
    btn.type = 'button';
    btn.onclick = async () => {
      if (confirmMsg) {
        const confirmFn = this.doc.defaultView?.confirm || globalThis.confirm;
        if (typeof confirmFn === 'function' && !confirmFn(confirmMsg)) {
          return;
        }
      }
      btn.disabled = true;
      try {
        const r = await this.hooks.api(
          `/api/skill-proposals/${encodeURIComponent(p.id)}/${path}`,
          {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(typeof body === 'function' ? body() : body),
          },
        );
        const data = await r.json().catch(() => ({}));
        if (!r.ok || data.ok === false) {
          if (data.cli_command) {
            this.hooks.notify?.(`请在终端运行评测命令：${data.cli_command}`);
          }
          throw new Error(data.error || `HTTP ${r.status}`);
        }
        if (path === 'evaluate' && r.status === 202) {
          this.hooks.notify?.('RSI A/B 已在隔离环境启动，稍后自动刷新结果');
        }
        const listRes = await this.hooks.api('/api/skill-proposals');
        const listData = listRes?.ok ? await listRes.json().catch(() => null) : null;
        if (this.data?.memory && listData?.ok && Array.isArray(listData.proposals)) {
          this.data.memory = {
            ...this.data.memory,
            skill_proposals: listData.proposals,
            skill_proposal_count: listData.proposals.length,
          };
        }
        this.renderBody({ quiet: true });
      } catch (err) {
        this.hooks.notify?.(`操作未完成：${err?.message || err}`);
      } finally {
        btn.disabled = false;
      }
    };
    return btn;
  }

  renderSkillEvalBlock(p) {
    const wrap = this.el('div', 'dash-skill-eval');
    const ev = p.evaluation || {};
    let text = '尚未运行 RSI A/B 评测（启用前需对当前草稿完成有效隔离评测）';
    if (ev.status === 'running') {
      text = 'RSI A/B 隔离评测运行中…';
    } else if (ev.status === 'failed') {
      text = `RSI A/B 评测失败：${ev.error || '请查看日志或用命令行重跑'}`;
    } else if (ev.status === 'completed') {
      const delta = Number(ev.delta || 0);
      const sign = delta >= 0 ? '+' : '';
      const match = p.evaluation_matches_draft ? '匹配当前草稿' : '草稿已修改，旧评测已失效';
      const isoMode = ev.isolation?.mode === 'os_sandbox' ? 'OS 沙箱隔离' : '只读受限档位（无 bash/write/edit）';
      text =
        `RSI A/B（${ev.case_count || 0} 例）：基线 ${ev.baseline_score} → 候选 ${ev.candidate_score}` +
        `（Δ ${sign}${delta}）· 硬门禁 ${ev.hard_gate_all ? '全部通过' : '未全部通过'} · ${match} · ${isoMode}`;
    }
    wrap.appendChild(this.el('div', 'dash-watch-receipt sp-eval-summary', text));
    if (p.cli_command) {
      const cli = this.el('div', 'dash-mem-item-sub', `独立评测命令：${p.cli_command}`);
      wrap.appendChild(cli);
    }
    return wrap;
  }

  renderSkillProposalCard(p) {
    const statusLabels = {
      pending: '待审阅',
      suggestion: '仅建议',
      rejected: '已拒绝',
      enabled: '已启用',
      revoked: '已撤回',
    };
    const card = this.el('div', 'dash-card dash-skill-card');
    card.dataset.proposalId = p.id || '';
    const head = this.el('div', 'dash-card-head');
    head.appendChild(this.el('div', 'dash-card-title', p.title || '未命名提案'));
    const badges = this.el('div', 'dash-watch-meta');
    badges.appendChild(
      this.el('span', `dash-state-badge st-${p.status || 'pending'} sp-status`, statusLabels[p.status] || p.status || '待审阅'),
    );
    const kindLabel =
      p.route === 'procedure'
        ? p.proposal_action === 'improve'
          ? '改进已有技能'
          : '新增技能'
        : p.route_label || '建议';
    badges.appendChild(this.el('span', 'dash-mem-item-sub sp-route-label', kindLabel));
    head.appendChild(badges);
    card.appendChild(head);
    card.appendChild(this.el('div', 'dash-mem-item-sub', `触发：${p.trigger || '-'}`));
    const targetText =
      p.route === 'procedure'
        ? `目标：${p.skill_name || '-'} · 角色 ${p.role || 'main'}（SKILL.md）`
        : `分流：${p.route_label || p.target}（仅建议，不自动写入）`;
    card.appendChild(this.el('div', 'dash-mem-item-sub sp-target', targetText));
    if (p.existing_skill?.name) {
      const origin = p.existing_skill.origin === 'user' ? '用户技能' : '内置技能';
      card.appendChild(
        this.el('div', 'dash-mem-item-sub', `已有技能比对：命中${origin} ${p.existing_skill.name}，将作为改进审阅`),
      );
    } else if (Array.isArray(p.similar_skills) && p.similar_skills.length) {
      const sim = p.similar_skills.map((s) => `${s.name} (${Math.round((s.overlap || 0) * 100)}%)`).join('，');
      card.appendChild(this.el('div', 'dash-mem-item-sub', `已有技能比对：无同名技能；相近 ${sim}`));
    }
    const details = this.el('details', 'dash-watch-details');
    details.appendChild(this.el('summary', '', '依据与来源'));
    details.appendChild(this.el('div', 'dash-watch-receipt', p.evidence || p.do_instead || '-'));
    if (Array.isArray(p.sources) && p.sources.length) {
      const ul = this.el('ul', 'dash-skill-sources');
      p.sources.forEach((s) => ul.appendChild(this.el('li', '', String(s))));
      details.appendChild(ul);
    }
    card.appendChild(details);
    if (p.route !== 'procedure') {
      card.appendChild(this.el('div', 'dash-watch-receipt', p.do_instead || '-'));
      if (p.status === 'suggestion') {
        const advActions = this.el('div', 'dash-watch-actions');
        advActions.appendChild(this.skillProposalAction(p, '忽略此建议', 'btn sm subtle sp-reject', 'reject'));
        card.appendChild(advActions);
      }
      return card;
    }
    card.appendChild(this.el('label', 'dash-mem-item-sub', 'SKILL.md 草稿（修改保存后需重新评测）'));
    const editor = this.el('textarea', 'dash-skill-editor sp-draft-editor');
    editor.rows = 9;
    editor.spellcheck = false;
    editor.value = p.draft_skill_md || '';
    card.appendChild(editor);
    card.appendChild(this.renderSkillEvalBlock(p));
    if (!p.can_enable && p.enable_block_reason) {
      card.appendChild(this.el('div', 'dash-mem-item-sub sp-block-reason', `启用条件：${p.enable_block_reason}`));
    }
    const actions = this.el('div', 'dash-watch-actions');
    if (p.status !== 'rejected') {
      actions.appendChild(
        this.skillProposalAction(p, '保存草稿', 'btn sm subtle sp-save-draft', 'draft', () => ({
          draft_skill_md: editor.value,
        })),
      );
      actions.appendChild(
        this.skillProposalAction(p, '运行 RSI A/B', 'btn sm subtle sp-run-eval', 'evaluate', {
          specialist: p.role || 'main',
          tier: 'canary',
          max_cases: 2,
        }),
      );
    }
    const enableBtn = this.skillProposalAction(
      p,
      '确认启用',
      'btn sm primary sp-enable',
      'enable',
      { confirm: true, role: p.role || 'main' },
      `确认将技能「${p.skill_name}」启用给角色 ${p.role || 'main'}？仅本次确认的版本生效，可随时撤回。`,
    );
    enableBtn.disabled = !p.can_enable;
    if (p.enable_block_reason) {
      enableBtn.title = p.enable_block_reason;
    }
    actions.appendChild(enableBtn);
    if (p.status === 'enabled') {
      actions.appendChild(
        this.skillProposalAction(
          p,
          '撤回',
          'btn sm subtle danger sp-revoke',
          'revoke',
          {},
          `确认撤回技能「${p.skill_name}」？将移除本次启用或恢复启用前版本。`,
        ),
      );
    }
    if (p.status === 'pending' || p.status === 'revoked') {
      actions.appendChild(this.skillProposalAction(p, '拒绝', 'btn sm subtle sp-reject', 'reject'));
    }
    card.appendChild(actions);
    return card;
  }

  async loadCompactionDetail(rec, container) {
    const key = `${rec.session_id}_${rec.seq}`;
    let entry;
    if (!this.compactionDetailCache.has(key)) {
      container.replaceChildren(this.el('div', 'dash-empty sm', '加载压缩详情…'));
      try {
        const res = await this.hooks.api(
          `/api/dashboard/compactions/detail?session_id=${encodeURIComponent(rec.session_id)}&seq=${encodeURIComponent(rec.seq)}`,
        );
        if (!res || !res.ok) {
          throw new Error(`HTTP ${res ? res.status : 0}`);
        }
        entry = await res.json();
      } catch {
        entry = { error: true };
      }
      if (entry && !entry.error) {
        // Bound in-memory detail cache to 30 entries to avoid unbounded growth.
        if (this.compactionDetailCache.size >= 30) {
          const oldest = this.compactionDetailCache.keys().next().value;
          if (oldest !== undefined) {
            this.compactionDetailCache.delete(oldest);
          }
        }
        this.compactionDetailCache.set(key, entry);
      }
    }
    const detail = this.compactionDetailCache.get(key) || entry || {};
    container.replaceChildren();
    if (detail.error) {
      const owner = container.closest?.('details');
      if (owner?.dataset) {
        delete owner.dataset.loaded;
      }
      container.appendChild(this.el('div', 'dash-empty sm', '详情加载失败，请稍后重试。'));
      return;
    }
    const meta = this.el(
      'div',
      'dash-comp-meta',
      `输入 ${formatCompactTokens(detail.input_tokens)} · 输出 ${formatCompactTokens(detail.output_tokens)} · 缓存 ${formatCompactTokens(detail.cached_input_tokens)} · 台账 ${detail.ledger_item_count || 0} 条`,
    );
    container.appendChild(meta);
    if (detail.ledger) {
      container.appendChild(this.el('div', 'dash-comp-subhead', 'Constraint ledger'));
      container.appendChild(this.el('pre', 'dash-comp-pre', detail.ledger));
    }
    container.appendChild(this.el('div', 'dash-comp-subhead', 'Task summary'));
    container.appendChild(this.el('pre', 'dash-comp-pre', detail.summary || '（空）'));
    const actions = this.el('div', 'dash-comp-actions');
    if (detail.thread_key) {
      const jump = this.el('button', 'btn subtle sm', '跳转到会话');
      jump.type = 'button';
      jump.onclick = () => {
        this.close();
        this.hooks.onNavigateThread?.(detail.thread_key);
      };
      actions.appendChild(jump);
    }
    container.appendChild(actions);
  }

  async submitCompactionArchive(rec, input, statusEl, onDone) {
    if (this.archiveSubmitting) {
      return;
    }
    const notes = String(input.value || '').trim();
    this.archiveSubmitting = true;
    this.archiveError = '';
    for (const ctrl of (input.parentElement || input.parentNode)?.children || []) {
      if (ctrl && typeof ctrl.tagName === 'string') {
        ctrl.disabled = true;
      }
    }
    statusEl.textContent = '收录中…';
    try {
      const res = await this.hooks.api('/api/dashboard/compactions/archive', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session_id: rec.session_id, seq: rec.seq, notes }),
      });
      const data = res && res.ok ? await res.json() : null;
      if (!data || !data.ok) {
        throw new Error('archive failed');
      }
      this.compactionsAppliedSeq = (this.compactionsReqSeq || 0) + 1;
      const requestedDays = this.days;
      const [compRes, casesRes] = await Promise.all([
        this.hooks.api(`/api/dashboard/compactions?days=${requestedDays}`).catch(() => null),
        this.hooks.api('/api/dashboard/compactions/cases').catch(() => null),
      ]);
      if (compRes && compRes.ok && requestedDays === this.days) {
        const fresh = await compRes.json().catch(() => null);
        if (fresh) {
          this.compactions = fresh;
          this.compactionsLoadedDays = requestedDays;
        }
      }
      if (casesRes && casesRes.ok && requestedDays === this.days) {
        const cp = await casesRes.json().catch(() => null);
        if (cp) {
          this.compactionCases = cp.cases || [];
          this.compactionCli = cp.cli_command || '';
        }
      }
      this.archiveDraftKey = '';
      this.archiveDraftText = '';
      this.archiveError = '';
      this.archiveSubmitting = false;
      input.blur?.();
      onDone?.();
      this.renderBody({ quiet: true });
    } catch {
      this.archiveSubmitting = false;
      this.archiveError = '收录失败，请重试';
      statusEl.textContent = this.archiveError;
      for (const ctrl of (input.parentElement || input.parentNode)?.children || []) {
        if (ctrl && typeof ctrl.tagName === 'string') {
          ctrl.disabled = false;
        }
      }
      input.blur?.();
      if (this.tab === 'compactions' && this.archiveDraftKey) {
        this.renderBody({ quiet: true });
      }
    }
  }

  compactionRow(rec) {
    const key = `${rec.session_id}_${rec.seq}`;
    const det = this.el('details', 'dash-comp-item');
    det.dataset.detailKey = `comp_${key}`;
    if (this.archiveDraftKey === key) {
      det.open = true;
    }
    const summary = this.el('summary', 'dash-comp-summary');
    const av = this.el('span', 'dash-task-avatar');
    av.innerHTML = renderSpecialistAvatar(rec.specialist);
    const main = this.el('div', 'dash-compact-main');
    const title = this.el('div', 'dash-compact-title');
    title.append(
      this.el('span', '', `${rec.specialist} · ${formatTaskTime(rec.occurred_at)}`),
      this.el('span', `dash-comp-badge ${rec.trigger === 'manual' ? 'manual' : ''}`, rec.trigger === 'manual' ? '手动' : '自动'),
    );
    if (rec.profile === 'v2') {
      title.appendChild(this.el('span', 'dash-comp-badge v2', 'v2'));
    }
    const secs = (Number(rec.duration_ms || 0) / 1000).toFixed(1);
    const subText = rec.summary_preview
      ? String(rec.summary_preview).replace(/\s+/g, ' ').slice(0, 96)
      : `台账 ${rec.ledger_item_count || 0} 条`;
    main.append(title, this.el('div', 'dash-compact-sub', subText));
    const delta = this.el('div', 'dash-comp-delta');
    delta.append(
      this.el('span', 'dash-comp-tokens', `${formatCompactTokens(rec.pre_tokens)} → ${formatCompactTokens(rec.post_tokens)}`),
      this.el('span', 'dash-comp-sub muted', `耗时 ${secs}s · 压缩 ${(Number(rec.compression_ratio || 0) * 100).toFixed(0)}%`),
    );
    const archiveBtn = this.el(
      'button',
      `btn subtle sm dash-comp-archive${rec.archived ? ' archived' : ''}`,
      rec.archived ? '已收录' : '收录为 Eval Case',
    );
    archiveBtn.type = 'button';
    archiveBtn.onclick = (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      if (rec.archived) {
        const casesCard = this.doc.getElementById('dashArchivedCases');
        casesCard?.scrollIntoView?.({ behavior: 'smooth', block: 'start' });
        return;
      }
      if (this.archiveDraftKey !== key) {
        this.archiveDraftKey = key;
        this.archiveDraftText = '';
        this.archiveError = '';
      }
      this.detailState.set(`comp_${key}`, true);
      const owner = ev.currentTarget?.closest?.('details');
      if (owner) {
        owner.open = true;
      }
      this.renderBody({ quiet: true });
      this.bodyEl()?.querySelector('.dash-comp-note-input')?.focus?.();
    };
    summary.append(av, main, delta, archiveBtn);
    det.appendChild(summary);

    if (this.archiveDraftKey === key && !rec.archived) {
      const form = this.el('div', 'dash-comp-archive-form');
      const input = this.el('input', 'input dash-comp-note-input');
      input.type = 'text';
      input.placeholder = '简短备注（可选，例如：漏记在途 task_id / 旧工作树禁令冲突）';
      input.maxLength = 500;
      input.value = this.archiveDraftText || '';
      input.oninput = () => {
        this.archiveDraftText = input.value;
      };
      const status = this.el('span', 'dash-comp-sub muted', this.archiveError || '');
      const okBtn = this.el('button', 'btn primary sm', '确认收录');
      okBtn.type = 'button';
      okBtn.onclick = () => {
        void this.submitCompactionArchive(rec, input, status, () => {
          rec.archived = true;
        });
      };
      const cancelBtn = this.el('button', 'btn subtle sm', '取消');
      cancelBtn.type = 'button';
      cancelBtn.onclick = () => {
        this.archiveDraftKey = '';
        this.archiveDraftText = '';
        this.archiveError = '';
        input.blur?.();
        this.renderBody({ quiet: true });
      };
      input.disabled = Boolean(this.archiveSubmitting);
      okBtn.disabled = Boolean(this.archiveSubmitting);
      cancelBtn.disabled = Boolean(this.archiveSubmitting);
      form.append(input, okBtn, cancelBtn, status);
      det.appendChild(form);
    }

    const detailBox = this.el('div', 'dash-comp-detail');
    det.appendChild(detailBox);
    det.addEventListener('toggle', () => {
      if (det.open && !det.dataset.loaded) {
        det.dataset.loaded = '1';
        void this.loadCompactionDetail(rec, detailBox);
      }
    });
    return det;
  }

  renderCompactionsTab(body) {
    const data = this.compactions || {};
    const kpi = data.kpi || {};
    const kpis = this.el('div', 'dash-kpi-grid');
    kpis.append(
      this.kpiCard(
        '压缩总次数',
        String(kpi.total_count || 0),
        `自动 ${kpi.auto_count || 0} · 手动 ${kpi.manual_count || 0}`,
        renderWatchStateIcon('active'),
      ),
      this.kpiCard(
        '累计输入 Tokens',
        formatCompactTokens(kpi.input_tokens || 0),
        `输出 ${formatCompactTokens(kpi.output_tokens || 0)}`,
      ),
      this.kpiCard(
        '缓存命中率',
        `${(Number(kpi.cache_hit_rate || 0) * 100).toFixed(1)}%`,
        `缓存 ${formatCompactTokens(kpi.cached_input_tokens || 0)}`,
      ),
      this.kpiCard(
        '平均压缩比',
        `${(Number(kpi.avg_compression_ratio || 0) * 100).toFixed(1)}%`,
        `平均耗时 ${(Number(kpi.avg_duration_ms || 0) / 1000).toFixed(1)}s · 已收录 ${kpi.archived_cases || 0}`,
      ),
    );
    body.appendChild(kpis);

    const chartsRow = this.el('div', 'dash-grid-2-1');
    const trendCard = this.sectionCard(
      `近 ${this.days} 天压缩 Token 用量`,
      '柱：输入 / 输出 Tokens',
    );
    const chartWrap = this.el('div', 'dash-chart-wrap');
    chartWrap.innerHTML = renderCompactionDailyChart(data.daily || []);
    const tooltip = this.el('div', 'dash-tooltip hidden');
    chartWrap.appendChild(tooltip);
    this.bindChartHover(chartWrap, tooltip);
    trendCard.appendChild(chartWrap);
    chartsRow.appendChild(trendCard);

    const specCard = this.sectionCard('按分身统计', `近 ${this.days} 天`);
    const specs = data.specialists || [];
    if (!specs.length) {
      specCard.appendChild(this.el('div', 'dash-empty sm', '暂无压缩记录'));
    } else {
      const list = this.el('div', 'dash-compact-list');
      specs.forEach((s) => {
        const row = this.el('div', 'dash-compact-row');
        row.append(
          this.el('div', 'dash-compact-title', `${s.specialist} · ${s.count} 次`),
          this.el('div', 'dash-compact-sub', `输入 ${formatCompactTokens(s.input_tokens)} · 输出 ${formatCompactTokens(s.output_tokens)}`),
        );
        list.appendChild(row);
      });
      specCard.appendChild(list);
    }
    chartsRow.appendChild(specCard);
    body.appendChild(chartsRow);

    const recentCard = this.sectionCard(
      '最近压缩记录',
      '点击展开 Summary 与 Ledger',
    );
    const recent = data.recent || [];
    if (!recent.length) {
      recentCard.appendChild(this.el('div', 'dash-empty sm', '该时间范围内暂无压缩记录'));
    } else {
      const list = this.el('div', 'dash-comp-list');
      recent.forEach((r) => list.appendChild(this.compactionRow(r)));
      recentCard.appendChild(list);
    }
    body.appendChild(recentCard);

    const casesCard = this.sectionCard('已收录评测案例', `${this.compactionCases.length} 个`);
    casesCard.id = 'dashArchivedCases';
    const toolbar = this.el('div', 'dash-comp-toolbar');
    if (this.compactionCli) {
      const cmd = this.el('code', 'dash-comp-cmd', this.compactionCli);
      const copyBtn = this.el('button', 'btn subtle sm', '复制评测命令');
      copyBtn.type = 'button';
      copyBtn.onclick = async () => {
        try {
          await globalThis.navigator?.clipboard?.writeText?.(this.compactionCli);
          copyBtn.textContent = '已复制';
        } catch {
          copyBtn.textContent = '请手动复制';
        }
      };
      toolbar.append(cmd, copyBtn);
      casesCard.appendChild(toolbar);
    }
    if (!this.compactionCases.length) {
      casesCard.appendChild(this.el('div', 'dash-empty sm', '尚未收录 Case；在上方压缩记录右侧点击「收录为 Eval Case」即可沉淀离线回归样本。'));
    } else {
      const list = this.el('div', 'dash-compact-list');
      this.compactionCases.forEach((c) => {
        const row = this.el('div', 'dash-comp-case-row');
        const main = this.el('div', 'dash-compact-main');
        const title = this.el('div', 'dash-compact-title', `${c.case_id} · ${formatTaskTime(c.archived_at)}`);
        const preview = c.notes
          ? `备注：${c.notes}`
          : (c.summary_preview || '').replace(/\s+/g, ' ').slice(0, 100);
        const sizeMb = (Number(c.size_bytes || 0) / (1024 * 1024)).toFixed(1);
        main.append(
          title,
          this.el('div', 'dash-compact-sub', preview || '（无备注）'),
          this.el('div', 'dash-comp-sub muted', `${(c.tags || []).map((t) => `#${t}`).join(' ')} ${sizeMb} MB`),
        );
        const dl = this.el('a', 'btn subtle sm', '下载 JSON');
        dl.href = `/api/dashboard/compactions/cases/download?case_id=${encodeURIComponent(c.case_id)}`;
        dl.setAttribute('download', `${c.case_id}.json`);
        row.append(main, dl);
        list.appendChild(row);
      });
      casesCard.appendChild(list);
    }
    body.appendChild(casesCard);
  }

  renderMemoryLibrary(body) {
    const mem = this.data.memory || {};
    const allItems = this.memoryItems();
    const items = allItems.filter((i) => !i.redirect);
    const commits = mem.commits || [];
    let sel = allItems.find(
      (i) => i.kind === this.memorySel.kind && i.key === this.memorySel.key,
    );
    if (sel?.redirect) {
      const targetSlug = sel.redirect.split('/').pop().replace(/\.md$/, '');
      const target = items.find((i) => i.kind === 'domain' && i.key === targetSlug);
      this.memorySel = target
        ? { kind: target.kind, key: target.key }
        : { kind: 'global', key: 'MEMORY.md' };
      sel = undefined;
    } else if (
      !sel &&
      this.memorySel.kind !== 'commits' &&
      this.memorySel.kind !== 'skills'
    ) {
      this.memorySel = { kind: 'global', key: 'MEMORY.md' };
    }
    const layout = this.el('div', 'dash-memory-layout');
    const nav = this.el('aside', 'dash-memory-nav');
    nav.appendChild(this.el('div', 'dash-mem-sec', '共享记忆库（已过滤旧 redirect 桩）'));
    const proposals = Array.isArray(mem.skill_proposals) ? mem.skill_proposals : [];
    if (proposals.length) {
      const sBtn = this.el(
        'button',
        'dash-mem-item' + (this.memorySel.kind === 'skills' ? ' active' : ''),
        `技能提案 (${proposals.length})`,
      );
      sBtn.type = 'button';
      sBtn.dataset.focusKey = 'mem:skills:skills';
      sBtn.onclick = () => {
        this.memorySel = { kind: 'skills', key: 'skills' };
        this.renderBody();
      };
      nav.appendChild(sBtn);
    }
    items.forEach((item) => {
      const active =
        this.memorySel.kind === item.kind && this.memorySel.key === item.key;
      const btn = this.el('button', 'dash-mem-item' + (active ? ' active' : ''));
      btn.type = 'button';
      btn.dataset.focusKey = `mem:${item.kind}:${item.key}`;
      const titleEl = this.el('div', 'dash-mem-item-title', item.title);
      titleEl.title = item.title;
      btn.appendChild(titleEl);
      btn.appendChild(this.el('div', 'dash-mem-item-sub', item.sub));
      btn.onclick = () => {
        this.memorySel = { kind: item.kind, key: item.key };
        this.renderBody();
      };
      nav.appendChild(btn);
    });
    if (commits.length) {
      nav.appendChild(this.el('div', 'dash-mem-sec', 'Git 历史'));
      const cBtn = this.el(
        'button',
        'dash-mem-item' + (this.memorySel.kind === 'commits' ? ' active' : ''),
        `最近 ${commits.length} 次提交`,
      );
      cBtn.type = 'button';
      cBtn.dataset.focusKey = 'mem:commits:';
      cBtn.onclick = () => {
        this.memorySel = { kind: 'commits', key: '' };
        this.renderBody();
      };
      nav.appendChild(cBtn);
    }
    layout.appendChild(nav);

    const pane = this.el('div', 'dash-memory-pane');
    if (this.memorySel.kind === 'commits' && commits.length) {
      const tl = this.el('div', 'dash-commit-timeline');
      const graph = this.el('div', 'dash-commit-graph-col');
      graph.innerHTML = renderCommitGraph(commits.length);
      const rows = this.el('div', 'dash-commit-rows');
      commits.forEach((c) => {
        const row = this.el('div', 'dash-commit-row');
        row.appendChild(this.el('span', 'dash-commit-subject', c.subject));
        const meta = this.el('span', 'dash-commit-meta', `${c.hash} · ${c.date}`);
        row.appendChild(meta);
        rows.appendChild(row);
      });
      tl.append(graph, rows);
      pane.appendChild(tl);
    } else if (this.memorySel.kind === 'skills' && proposals.length) {
      pane.appendChild(this.el('div', 'dash-mem-pane-title', `技能提案 (${proposals.length})`));
      proposals.forEach((p) => {
        pane.appendChild(this.renderSkillProposalCard(p));
      });
    } else {
      const cur =
        items.find(
          (i) => i.kind === this.memorySel.kind && i.key === this.memorySel.key,
        ) || items[0];
      if (cur) {
        if (cur.kind === 'global' && mem.global_truncated) {
          pane.appendChild(this.el('div', 'dash-empty', '内容较长已截断展示前 32KB，完整内容请查看仓库 MEMORY.md。'));
        }
        if (cur.kind === 'topic' && mem.topics_truncated) {
          pane.appendChild(this.el('div', 'dash-empty', `共 ${mem.total_topics || ''} 个主题，当前仅展示最近更新的前 30 个。`));
        }
        pane.appendChild(this.el('div', 'dash-mem-pane-title', cur.title));
        const article = this.el('article', 'dash-mem-markdown md-body');
        const text = cur.content || '_（暂无内容）_';
        article.innerHTML = this.mdRenderer(text);
        hydrateMathElements(article, { doc: this.doc });
        article.querySelectorAll('a').forEach((a) => {
          const href = String(a.getAttribute('href') || '');
          if (href.startsWith('#')) {
            return;
          }
          a.setAttribute('rel', 'noopener noreferrer');
          a.setAttribute('target', '_blank');
        });
        pane.appendChild(article);
      } else {
        pane.appendChild(this.el('div', 'dash-empty', '正在加载记忆库…'));
      }
    }
    layout.appendChild(pane);
    body.appendChild(layout);
  }

  renderMemoryTab(body) {
    body.appendChild(this.renderMemoryStatusBar());
    if (this.memoryView === 'runs') {
      this.renderDreamingRuns(body);
      if (!this.dreaming) {
        void this.ensureDreamingLoaded();
      }
      return;
    }
    if (this.memoryView === 'conflicts') {
      this.renderDreamingConflicts(body);
      if (!this.dreaming) {
        void this.ensureDreamingLoaded();
      }
      return;
    }
    this.renderMemoryLibrary(body);
    if (!this.dreaming) {
      void this.ensureDreamingLoaded({ quiet: true });
    }
  }
}
