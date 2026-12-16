import {
  formatCompactTokens,
  formatUsd,
  renderCommitGraph,
  renderCompactionDailyChart,
  renderCompletionRing,
  renderSparkline,
  renderSpecialistAvatar,
  renderSpecialistDonut,
  renderUsageTrendChart,
  renderWatchStateIcon,
} from './dashboard_charts.js';
import { ImSettingsController } from './im_settings.js';
import { createDomPurifySanitizer } from './sanitize.js';
import { createMarkdownRenderer } from './markdown.js';

const TABS = [
  { id: 'overview', label: '总览' },
  { id: 'watches', label: '自动化' },
  { id: 'specialists', label: '分身与用量' },
  { id: 'compactions', label: '上下文压缩' },
  { id: 'memory', label: '记忆' },
];

const SPEC_META = {
  main: { role: '主助理 · 调度', tone: 'accent' },
  coder: { role: '编码 · 修复', tone: 'accent-2' },
  top_talent: { role: '架构 · 挑刺', tone: 'ok' },
  doc_research: { role: '资料 · 调研', tone: 'warn' },
  eval: { role: '评测 · 验真', tone: 'err' },
};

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
    this.watches = [];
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
    const focusables = sheet
      .querySelectorAll('button, [href], input, select, [tabindex]')
      .filter((n) => !n.disabled && n.tabIndex !== -1);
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
      const [dashRes, watchRes, imRes] = await Promise.all([
        this.hooks.api(`/api/dashboard?days=${this.days}&include_memory=0`, reqOpt),
        this.hooks.api('/api/watches', reqOpt),
        this.hooks.api('/api/im/status', reqOpt).catch(() => null),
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
      this.watches = (watchPayload.watches || []).map((w) => {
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
      if (!quiet) {
        this.renderChrome();
      }
      this.renderBody({ quiet });
      if (this.tab === 'compactions') {
        void this.ensureCompactionsLoaded({ force: true });
      }
    } catch (err) {
      if (err?.name === 'AbortError' || seq !== this.refreshSeq || quiet) {
        return;
      }
      const body = this.bodyEl();
      if (body) {
        body.replaceChildren(
          this.el('div', 'dash-empty', '看板数据加载失败，请稍后点击刷新重试。'),
        );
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
        tabsBox.replaceChildren();
        TABS.forEach((t) => {
          const btn = this.el('button', 'settings-tab dash-tab' + (t.id === this.tab ? ' active' : ''), t.label);
          btn.type = 'button';
          btn.setAttribute('role', 'tab');
          btn.setAttribute('aria-selected', t.id === this.tab ? 'true' : 'false');
          btn.onclick = () => this.switchTab(t.id);
          tabsBox.appendChild(btn);
        });
      }
      const range = this.doc.getElementById(`${prefix}dashRange`);
      if (range) {
        range.value = String(this.days);
        range.onchange = () => {
          this.days = Number(range.value) === 30 ? 30 : 14;
          void this.refresh();
        };
      }
      const refreshBtn = this.doc.getElementById(`${prefix}dashRefreshBtn`);
      if (refreshBtn) {
        refreshBtn.onclick = () => {
          void this.refresh();
        };
      }
    }
  }

  switchTab(tab) {
    if (!TABS.some((t) => t.id === tab)) {
      return;
    }
    this.tab = tab;
    this.hideTooltip();
    this.renderChrome();
    this.renderBody();
  }

  renderBody({ quiet = false } = {}) {
    const body = this.bodyEl();
    if (!body || !this.data) {
      return;
    }
    const focused = this.doc.activeElement;
    const editingNotify =
      focused &&
      this.notifyCardEl &&
      isWithin(focused, this.notifyCardEl) &&
      /^(INPUT|TEXTAREA|SELECT)$/.test(String(focused.tagName || '').toUpperCase());
    if (quiet && this.tab === 'watches' && editingNotify) {
      this.syncNotifySummary();
      if (this.watchListEl) {
        this.renderWatchList(this.watchListEl);
      }
      return;
    }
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
    const openKeys = quiet
      ? Array.from(body.querySelectorAll('details[open][data-detail-key]'), (d) => d.dataset.detailKey)
      : [];
    const activeFilter = quiet && this.filterBarEl && isWithin(this.doc.activeElement, this.filterBarEl)
      ? this.doc.activeElement.dataset?.filterKey || ''
      : '';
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
    if (quiet) {
      body.scrollTop = prevScroll;
      const esc = (typeof CSS !== 'undefined' && CSS.escape) ? CSS.escape : (v) => String(v);
      for (const key of openKeys) {
        const det = body.querySelector(`details[data-detail-key="${esc(key)}"]`);
        if (det) {
          det.open = true;
        }
      }
      if (activeFilter && this.filterBarEl) {
        const next = this.filterBarEl.querySelector(`[data-filter-key="${esc(activeFilter)}"]`);
        next?.focus?.();
      }
    }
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
      if (force || this.compactionsLoadingDays !== this.days) {
        this.compactionsPendingReload = true;
      }
      return;
    }
    if (!force && this.compactions && this.compactionsLoadedDays === this.days) {
      return;
    }
    this.compactionsLoading = true;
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
      if (this.tab === 'compactions' && !this.compactions) {
        const body = this.bodyEl();
        body?.replaceChildren(
          this.el('div', 'dash-empty', '压缩统计加载失败，请稍后点击刷新重试。'),
        );
      }
    } finally {
      this.compactionsLoading = false;
      if (
        succeeded &&
        this.opened &&
        (this.compactionsPendingReload || this.compactionsLoadedDays !== this.days) &&
        this.tab === 'compactions'
      ) {
        this.compactionsPendingReload = false;
        void this.ensureCompactionsLoaded({ force: true });
      }
    }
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

  renderOverviewTab(body) {
    const ov = this.data.overview || {};
    const kpis = this.el('div', 'dash-kpi-grid');
    const todayTok = ov.today_bj_input_tokens !== undefined
      ? (ov.today_bj_input_tokens || 0) + (ov.today_bj_output_tokens || 0)
      : (ov.today_input_tokens || 0) + (ov.today_output_tokens || 0);
    kpis.append(
      this.kpiCard(
        '进行中的盯盘',
        String(ov.active_watches || 0),
        `共 ${(this.watches || []).length} 个盯盘与定时提醒`,
        renderWatchStateIcon('active'),
      ),
      this.kpiCard(
        '待你拍板',
        String(ov.pending_decisions || 0),
        ov.pending_decisions > 0 ? '有审批或计划等待确认' : '暂无阻塞审批',
        renderWatchStateIcon('need_decision'),
      ),
      this.kpiCard(
        '今日 Tokens 与预估花费',
        formatCompactTokens(todayTok),
        `${formatUsd(ov.today_cost_usd)} · 近 ${this.days} 天 ${formatUsd(ov.period_cost_usd)}`,
        renderSpecialistAvatar('eval'),
      ),
      this.kpiCard(
        '已完成任务',
        String(ov.completed_tasks || 0),
        `累计 ${ov.total_tasks || 0} 个 · 当前运行 ${ov.running_tasks || 0}`,
        renderWatchStateIcon('done'),
      ),
    );
    body.appendChild(kpis);
    const attention = Array.isArray(ov.attention_tasks) ? ov.attention_tasks : [];
    if (attention.length) {
      const attnCard = this.sectionCard('待你拍板 / 正在跑', `${attention.length} 项`);
      const attnList = this.el('div', 'dash-compact-list');
      for (const t of attention) {
        const row = this.el('button', 'dash-attn-row');
        row.type = 'button';
        const titleText = cleanTaskTitle(t.thread_title || t.title) || t.task_id;
        const titleEl = this.el('div', 'dash-attn-title', titleText);
        titleEl.title = titleText;
        const sub = t.waiting_brief ? `等待：${t.waiting_brief}` : (t.specialist || 'main');
        row.append(
          this.el('span', `dash-state-badge st-${t.status}`, STATE_LABELS[t.status] || t.status),
          titleEl,
          this.el('span', 'muted dash-attn-sub', sub),
        );
        row.onclick = () => {
          this.close();
          this.hooks.onNavigateThread?.(t.thread_key);
        };
        attnList.appendChild(row);
      }
      attnCard.appendChild(attnList);
      body.appendChild(attnCard);
    }
    const upcoming = Array.isArray(ov.upcoming_wakes) ? ov.upcoming_wakes : [];
    if (upcoming.length) {
      const upCard = this.sectionCard('即将触发', `${upcoming.length} 项`);
      const upList = this.el('div', 'dash-compact-list');
      for (const w of upcoming) {
        const row = this.el('button', 'dash-upcoming-row');
        row.type = 'button';
        const title = this.el('strong', 'dash-upcoming-title', w.name || w.watch_id);
        title.title = w.name || w.watch_id;
        row.append(
          this.el('span', `dash-state-badge st-${w.state}`, w.kind === 'schedule' ? '定时' : '盯盘'),
          title,
          this.el('span', 'muted', formatNextWake(w.next_check_at)),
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

    const chartsRow = this.el('div', 'dash-grid-2-1');
    const trendCard = this.sectionCard(
      'Token 用量趋势',
      '面积：输入+输出 · 柱：缓存命中',
    );
    const chartWrap = this.el('div', 'dash-chart-wrap');
    chartWrap.innerHTML = renderUsageTrendChart(this.data.usage_daily || []);
    const tooltip = this.el('div', 'dash-tooltip hidden');
    chartWrap.appendChild(tooltip);
    this.bindChartHover(chartWrap, tooltip);
    trendCard.appendChild(chartWrap);
    const legendRow = this.el('div', 'dash-chart-legend');
    legendRow.append(
      this.el('span', 'dash-legend-item', '● 输入 + 输出 Tokens'),
      this.el('span', 'dash-legend-item alt', '▪ 缓存 Tokens'),
    );
    trendCard.appendChild(legendRow);
    chartsRow.appendChild(trendCard);

    const donutCard = this.sectionCard('分身 Token 占比', `近 ${this.days} 天`);
    const donutBox = this.el('div', 'dash-donut-wrap');
    donutBox.innerHTML = renderSpecialistDonut(this.data.specialists || []);
    donutCard.appendChild(donutBox);
    donutCard.appendChild(this.buildDonutLegend(this.data.specialists || []));
    chartsRow.appendChild(donutCard);
    body.appendChild(chartsRow);

    const bottomRow = this.el('div', 'dash-grid-1-1');
    const watchCard = this.sectionCard('盯盘动态', '查看全部 →', 'watches');
    const activeWatches = this.watches
      .filter((w) => w.state !== 'done')
      .slice(0, 4);
    if (!activeWatches.length) {
      watchCard.appendChild(this.el('div', 'dash-empty sm', '暂无进行中的盯盘'));
    } else {
      const list = this.el('div', 'dash-compact-list');
      activeWatches.forEach((w) => list.appendChild(this.compactWatchRow(w)));
      watchCard.appendChild(list);
    }
    bottomRow.appendChild(watchCard);

    const actCard = this.sectionCard('最新分身动态', '分身与用量 →', 'specialists');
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
    const wakeText = w.state === 'paused'
      ? '已暂停，不会自动唤醒'
      : formatNextWake(w.next_check_at);
    main.append(
      titleEl,
      this.el('div', 'dash-compact-sub', `${kindLabel} · ${targetLabel} · ${wakeText}`),
    );
    row.append(st, main);
    return row;
  }

  taskRow(t) {
    const row = this.el('button', 'dash-task-row');
    row.type = 'button';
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
    row.onclick = () => {
      const tk = t.thread_key;
      this.close();
      this.hooks.onNavigateThread?.(tk);
    };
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
    [
      ['all', `全部 ${counts.all}`],
      ['schedule', `定时提醒 ${counts.schedule}`],
      ['watch', `盯盘 ${counts.watch}`],
    ].forEach(([id, label]) => {
      const btn = this.el('button', `dash-seg-btn${f.kind === id ? ' active' : ''}`, label);
      btn.type = 'button';
      btn.onclick = () => {
        this.watchFilter = id;
        this.automationFilters = { ...this.automationFilters, kind: id };
        this._saveAutomationFilters();
        this.renderBody({ quiet: true });
      };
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
    search.value = f.q;
    search.addEventListener('compositionstart', () => { this.filterComposing = true; });
    search.addEventListener('compositionend', () => {
      this.filterComposing = false;
      this.automationFilters = { ...this.automationFilters, q: search.value };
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
        this.automationFilters = { ...this.automationFilters, q: search.value };
        if (this.watchListEl) {
          this.renderWatchList(this.watchListEl);
        }
      }, 200);
    });
    bar.appendChild(search);
    const isFiltered = f.kind !== 'all' || f.status !== 'active' || f.target !== 'all' || f.group || f.q;
    if (isFiltered) {
      const clear = this.el('button', 'btn sm subtle', '清空筛选');
      clear.type = 'button';
      clear.onclick = () => {
        this.watchFilter = 'all';
        this.automationFilters = { kind: 'all', status: 'active', target: 'all', group: '', q: '' };
        this._saveAutomationFilters();
        this.renderBody({ quiet: true });
      };
      bar.appendChild(clear);
    }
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

  renderWatchList(container) {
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
  }

  watchCard(w) {
    const isSched = w.kind === 'schedule' || Boolean(w.schedule_id);
    const eff = effectiveWatchStatus(w);
    const isOpenLive = ['running', 'queued', 'need_decision', 'active'].includes(eff);
    const card = this.el('article', 'dash-watch-card');
    card.dataset.kind = isSched ? 'schedule' : 'watch';
    card.dataset.watchId = w.watch_id;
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
    const meta = this.el('div', 'dash-watch-meta');
    if (!isSched) {
      meta.append(
        this.el('span', '', `唤醒 ${budgetTxt}`),
        this.el('span', '', `Tokens ${tokTxt}`),
      );
    }
    meta.appendChild(
      this.el('span', '', w.state === 'paused'
        ? '已暂停，不会自动唤醒'
        : formatNextWake(w.display_next_at || w.next_check_at)),
    );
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
      details.dataset.detailKey = `cursor:${w.watch_id}`;
      details.appendChild(this.el('summary', '', '游标 · 工作项 · 长期备注'));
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
          this.hooks.onNavigateThread?.(run.thread_key || w.owner_thread_key);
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
    targetSel.dataset.watchId = String(w.watch_id || '');
    targetSel.disabled = this.targetPending.has(targetSel.dataset.watchId);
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
      jump.onclick = () => {
        this.close();
        this.hooks.onNavigateThread?.(w.owner_thread_key);
      };
      actions.appendChild(jump);
    }
    const mkBtn = (label, action, cls = 'btn sm subtle') => {
      const b = this.el('button', cls, label);
      b.type = 'button';
      b.onclick = async () => {
        b.disabled = true;
        try {
          const r = await this.hooks.api(
            `/api/watches/${encodeURIComponent(w.watch_id)}/control`,
            {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ action }),
            },
          );
          if (!r || !r.ok) {
            throw new Error(`HTTP ${r?.status || '错误'}`);
          }
          await this.refresh(true);
        } catch (err) {
          this.hooks.notify?.(`操作失败：${err?.message || err}`);
        } finally {
          b.disabled = false;
        }
      };
      return b;
    };
    const wid = String(w.watch_id || '');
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
      delBtn.onclick = async () => {
        const confirmFn = this.doc.defaultView?.confirm || globalThis.confirm;
        if (typeof confirmFn === 'function' && !confirmFn(`确认删除「${w.name || wid}」？历史会话仍会保留。`)) {
          return;
        }
        delBtn.disabled = true;
        try {
          const r = await this.hooks.api(`/api/watches/${encodeURIComponent(wid)}`, { method: 'DELETE' });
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
    return card;
  }

  renderSpecialistsTab(body) {
    const specs = this.data.specialists || [];
    const grid = this.el('div', 'dash-spec-grid');
    specs.forEach((s, idx) => {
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
    if (!this.compactionDetailCache.has(key)) {
      container.replaceChildren(this.el('div', 'dash-empty sm', '加载压缩详情…'));
      let entry;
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
      // Bound in-memory detail cache to 30 entries to avoid unbounded growth.
      if (this.compactionDetailCache.size >= 30) {
        const oldest = this.compactionDetailCache.keys().next().value;
        if (oldest !== undefined) {
          this.compactionDetailCache.delete(oldest);
        }
      }
      this.compactionDetailCache.set(key, entry);
    }
    const detail = this.compactionDetailCache.get(key) || {};
    container.replaceChildren();
    if (detail.error) {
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
    const notes = String(input.value || '').trim();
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
      this.archiveDraftKey = '';
      const requestedDays = this.days;
      const [compRes, casesRes] = await Promise.all([
        this.hooks.api(`/api/dashboard/compactions?days=${requestedDays}`).catch(() => null),
        this.hooks.api('/api/dashboard/compactions/cases').catch(() => null),
      ]);
      if (compRes && compRes.ok && requestedDays === this.days) {
        this.compactions = await compRes.json();
        this.compactionsLoadedDays = requestedDays;
      }
      if (casesRes && casesRes.ok && requestedDays === this.days) {
        const cp = await casesRes.json();
        this.compactionCases = cp.cases || [];
        this.compactionCli = cp.cli_command || '';
      }
      onDone?.();
      this.renderBody(true);
    } catch {
      statusEl.textContent = '收录失败，请重试';
    }
  }

  compactionRow(rec) {
    const key = `${rec.session_id}_${rec.seq}`;
    const det = this.el('details', 'dash-comp-item');
    det.dataset.detailKey = `comp_${key}`;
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
      this.archiveDraftKey = this.archiveDraftKey === key ? '' : key;
      this.renderBody(true);
    };
    summary.append(av, main, delta, archiveBtn);
    det.appendChild(summary);

    if (this.archiveDraftKey === key && !rec.archived) {
      const form = this.el('div', 'dash-comp-archive-form');
      const input = this.el('input', 'input dash-comp-note-input');
      input.type = 'text';
      input.placeholder = '简短备注（可选，例如：漏记在途 task_id / 旧工作树禁令冲突）';
      input.maxLength = 500;
      const status = this.el('span', 'dash-comp-sub muted', '');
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
        this.renderBody(true);
      };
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

  renderMemoryTab(body) {
    const mem = this.data.memory || {};
    const items = this.memoryItems();
    const commits = mem.commits || [];
    if (
      !items.some((i) => i.kind === this.memorySel.kind && i.key === this.memorySel.key) &&
      this.memorySel.kind !== 'commits' &&
      this.memorySel.kind !== 'skills'
    ) {
      this.memorySel = { kind: 'global', key: 'MEMORY.md' };
    }
    const layout = this.el('div', 'dash-memory-layout');
    const nav = this.el('aside', 'dash-memory-nav');
    nav.appendChild(this.el('div', 'dash-mem-sec', '共享记忆库（domains + 旧 topics）'));
    const proposals = Array.isArray(mem.skill_proposals) ? mem.skill_proposals : [];
    if (proposals.length) {
      nav.appendChild(
        this.el(
          'button',
          'dash-mem-item' + (this.memorySel.kind === 'skills' ? ' active' : ''),
          `技能提案 (${proposals.length})`,
        ),
      );
      const sBtn = nav.lastChild;
      sBtn.type = 'button';
      sBtn.onclick = () => {
        this.memorySel = { kind: 'skills', key: 'skills' };
        this.renderBody();
      };
    }
    items.forEach((item) => {
      const active =
        this.memorySel.kind === item.kind && this.memorySel.key === item.key;
      const btn = this.el('button', 'dash-mem-item' + (active ? ' active' : ''));
      btn.type = 'button';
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
      const sel =
        items.find(
          (i) => i.kind === this.memorySel.kind && i.key === this.memorySel.key,
        ) || items[0];
    if (sel.kind === 'global' && mem.global_truncated) {
      pane.appendChild(this.el('div', 'dash-empty', '内容较长已截断展示前 32KB，完整内容请查看仓库 MEMORY.md。'));
    }
    if (sel.kind === 'topic' && mem.topics_truncated) {
      pane.appendChild(this.el('div', 'dash-empty', `共 ${mem.total_topics || ''} 个主题，当前仅展示最近更新的前 30 个。`));
    }
      pane.appendChild(this.el('div', 'dash-mem-pane-title', sel.title));
      if (sel.redirect) {
        const targetSlug = sel.redirect.split('/').pop().replace(/\.md$/, '');
        const banner = this.el('div', 'dash-mem-item-sub', `已迁移至 ${sel.redirect}（点击跳转）`);
        banner.style.cursor = 'pointer';
        banner.onclick = () => {
          const target = items.find((i) => i.kind === 'domain' && i.key === targetSlug);
          if (target) {
            this.memorySel = { kind: target.kind, key: target.key };
            this.renderBody();
          }
        };
        pane.appendChild(banner);
      }
      const article = this.el('article', 'dash-mem-markdown md-body');
      const text = sel.content || '_（暂无内容）_';
      article.innerHTML = this.mdRenderer(text);
      article.querySelectorAll('a').forEach((a) => {
        const href = String(a.getAttribute('href') || '');
        if (href.startsWith('#')) {
          return;
        }
        a.setAttribute('rel', 'noopener noreferrer');
        a.setAttribute('target', '_blank');
      });
      pane.appendChild(article);
    }
    layout.appendChild(pane);
    body.appendChild(layout);
  }
}
