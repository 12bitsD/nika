import {
  escHtml,
  formatCompactTokens,
  formatUsd,
  renderCommitGraph,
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
  { id: 'watches', label: '盯盘' },
  { id: 'specialists', label: '分身与用量' },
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
    this.watchFilter = 'all';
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

  async refresh(quiet = false) {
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
        this.hooks.api(`/api/dashboard?days=${this.days}`, reqOpt),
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
      if (!this.opened || (ctrl && this.abortCtrl !== ctrl)) {
        return;
      }
      this.data = dash;
      this.watches = watchPayload.watches || [];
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
      this.syncPendingBadge(dash.overview?.pending_decisions || 0);
      this.renderChrome();
      this.renderBody({ quiet });
    } catch (err) {
      if (err?.name === 'AbortError' || !this.opened || quiet) {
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

  syncPendingBadge(count) {
    const pill = this.doc.getElementById('dashboardBadge');
    if (!pill) {
      return;
    }
    const n = Number(count) || 0;
    pill.textContent = n > 99 ? '99+' : String(n);
    pill.classList.toggle('hidden', n <= 0);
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
    } else if (this.tab === 'memory') {
      this.renderMemoryTab(body);
    } else {
      this.renderOverviewTab(body);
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
    const todayTok =
      (ov.today_input_tokens || 0) + (ov.today_output_tokens || 0);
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
    live._targetSeq = seq;
    this.abortCtrl?.abort();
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
      if (live._targetSeq !== seq) {
        return;
      }
      if (!r || !r.ok || data?.ok === false) {
        throw new Error(data?.error || String(r?.status || '网络错误'));
      }
      if (data.watch) {
        live.target_source = data.watch.target_source;
        w.target_source = data.watch.target_source;
      }
      this.syncNotifySummary();
      this.hooks.notify?.(
        next === 'feishu_dm'
          ? `已将「${w.name || w.watch_id}」设为飞书推送`
          : `已将「${w.name || w.watch_id}」设为仅 Web 展示`,
      );
    } catch (err) {
      if (live._targetSeq !== seq) {
        return;
      }
      live.target_source = prev;
      w.target_source = prev;
      select.value = prev;
      hintEl.textContent = this.watchTargetHintText(w);
      hintEl.classList.toggle('hidden', !hintEl.textContent);
      this.syncNotifySummary();
      this.hooks.notify?.(`更新投递渠道失败：${err?.message || err}`);
    } finally {
      if (live._targetSeq === seq) {
        this.targetPending.delete(watchId);
        select.disabled = false;
        const selects =
          this.watchListEl?.querySelectorAll?.('.dash-watch-target') || [];
        for (const el of selects) {
          if (el.dataset?.watchId === watchId) {
            el.disabled = false;
            el.value = watchTargetValue(live);
          }
        }
      }
    }
  }

  renderWatchesTab(body) {
    this.syncNotifySummary();
    body.appendChild(this.ensureNotifyCard());
    this.watchListEl = this.el('div', 'dash-watch-list');
    this.renderWatchList(this.watchListEl);
    body.appendChild(this.watchListEl);
  }

  renderWatchList(container) {
    container.replaceChildren();
    const bar = this.el('div', 'dash-filter-bar');
    const filters = this.el('div', 'dash-seg');
    [
      ['all', '全部'],
      ['watch', '盯盘'],
      ['schedule', '定时提醒'],
    ].forEach(([id, label]) => {
      const b = this.el('button', 'dash-seg-btn' + (this.watchFilter === id ? ' active' : ''), label);
      b.type = 'button';
      b.onclick = () => {
        this.watchFilter = id;
        this.renderBody();
      };
      filters.appendChild(b);
    });
    const newBtn = this.el('button', 'btn primary sm', '＋ 新建盯盘');
    newBtn.type = 'button';
    newBtn.onclick = () => {
      this.close();
      this.hooks.onNewWatch?.();
    };
    bar.append(filters, newBtn);
    container.appendChild(bar);

    const list = this.watches.filter(
      (w) => this.watchFilter === 'all' || (w.kind || 'watch') === this.watchFilter,
    );
    if (!list.length) {
      container.appendChild(
        this.el('div', 'dash-empty', '还没有盯盘或定时提醒。点击「新建盯盘」用计划模式描述目标即可创建。'),
      );
      return;
    }
    const grid = this.el('div', 'dash-watch-grid');
    list.forEach((w) => grid.appendChild(this.watchCard(w)));
    container.appendChild(grid);
  }

  watchCard(w) {
    const card = this.el('article', 'dash-watch-card');
    const head = this.el('div', 'dash-watch-head');
    const titleWrap = this.el('div', 'dash-watch-title-wrap');
    const st = this.el('span', `dash-state-badge st-${w.state}`);
    st.innerHTML = renderWatchStateIcon(w.state);
    st.appendChild(this.el('span', '', watchStateLabel(w.state)));
    titleWrap.append(st, this.el('span', 'dash-kind-tag', w.kind === 'schedule' ? '定时提醒' : '盯盘'));
    head.append(titleWrap, this.el('div', 'dash-watch-name', w.name || w.watch_id));
    card.appendChild(head);
    if (w.goal) {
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
    meta.append(
      this.el('span', '', `唤醒 ${budgetTxt}`),
      this.el('span', '', `Tokens ${tokTxt}`),
      this.el('span', '', w.state === 'paused'
        ? '已暂停，不会自动唤醒'
        : formatNextWake(w.next_check_at)),
    );
    card.appendChild(meta);

    const receipt = w.last_receipt || {};
    if (receipt.wake) {
      const receiptLine = this.el('div', 'dash-watch-receipt');
      const untilTxt = receipt.until_satisfied ? '终止条件已满足' : '继续观察中';
      const parts = [`最近回执 #${receipt.wake}`, untilTxt];
      if (receipt.exit_code !== undefined) {
        parts.push(`exit=${receipt.exit_code}`);
      }
      receiptLine.textContent = parts.join(' · ');
      card.appendChild(receiptLine);
    }

    const details = this.el('details', 'dash-watch-details');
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

    const targetRow = this.el('div', 'dash-watch-target-row');
    const targetLabel = this.el('span', 'dash-watch-target-label', '结果投递');
    const targetSel = this.el('select', 'dash-select dash-watch-target');
    targetSel.setAttribute(
      'aria-label',
      `${w.name || w.watch_id} 投递渠道`,
    );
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
    const hintEl = this.el(
      'div',
      'dash-watch-target-hint muted',
      this.watchTargetHintText(w),
    );
    hintEl.classList.toggle('hidden', !hintEl.textContent);
    targetSel.onchange = () => {
      void this.changeWatchTarget(w, targetSel, hintEl);
    };
    targetRow.append(targetLabel, targetSel);
    card.append(targetRow, hintEl);

    const actions = this.el('div', 'dash-watch-actions');
    const mkBtn = (label, action, cls = 'btn sm subtle') => {
      const b = this.el('button', cls, label);
      b.type = 'button';
      b.onclick = async () => {
        b.disabled = true;
        try {
          await this.hooks.api(
            `/api/watches/${encodeURIComponent(w.watch_id)}/control`,
            {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ action }),
            },
          );
          await this.refresh(true);
        } finally {
          b.disabled = false;
        }
      };
      return b;
    };
    const wid = w.watch_id;
    actions.appendChild(mkBtn('立即跑一轮', 'run_now', 'btn sm primary'));
    if (w.state === 'paused') {
      actions.appendChild(mkBtn('恢复', 'resume'));
    } else if (w.state !== 'done') {
      actions.appendChild(mkBtn('暂停', 'pause'));
    }
    if (w.state !== 'done') {
      actions.appendChild(mkBtn('结束', 'cancel', 'btn sm subtle danger'));
    }
    if (!wid.startsWith('watch_sched_')) {
      actions.appendChild(this.el('span', 'dash-watch-id muted', wid.slice(0, 16)));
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

  renderMemoryTab(body) {
    const mem = this.data.memory || {};
    const items = this.memoryItems();
    const commits = mem.commits || [];
    if (
      !items.some((i) => i.kind === this.memorySel.kind && i.key === this.memorySel.key) &&
      this.memorySel.kind !== 'commits'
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
        const card = this.el('div', 'dash-card');
        card.appendChild(this.el('div', 'dash-mem-item-title', p.title || '未命名提案'));
        card.appendChild(this.el('div', 'dash-mem-item-sub', `触发：${p.trigger || '-'}`));
        card.appendChild(this.el('div', '', `建议：${p.do_instead || '-'}`));
        if (p.target) {
          card.appendChild(this.el('div', 'dash-mem-item-sub', `目标：${p.target}`));
        }
        pane.appendChild(card);
      });
    } else {
      const sel =
        items.find(
          (i) => i.kind === this.memorySel.kind && i.key === this.memorySel.key,
        ) || items[0];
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
        a.setAttribute('rel', 'noopener noreferrer');
        a.setAttribute('target', '_blank');
      });
      pane.appendChild(article);
    }
    layout.appendChild(pane);
    body.appendChild(layout);
  }
}
