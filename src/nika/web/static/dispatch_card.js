import { copyText } from './controls.js';
import { planDispatchCardLayout } from './feed_provenance.js';
import { smoothStreamingText } from './fence_tracker.js';
import { MarkdownStreamView } from './stream_markdown.js';
import { canStopTask } from './task_stop_state.js';
import { TERMINAL_TASK_STATUS_SET } from './task_status.js';

const GOAL_COLLAPSE_CHARS = 360;
const PREVIEW_SNIPPET_CHARS = 160;
const DETAIL_CACHE_MAX = 100;
let dispatchCardSeq = 0;
// Card-local display pseudo-states ('stopped', 'handoff') are not TaskStatus.
const TERMINAL = new Set([
  ...TERMINAL_TASK_STATUS_SET,
  'stopped',
  'handoff',
]);
const detailCache = new Map();

// Shared 1s ticker for running cards/boards (unref'd in Node, cleared when idle).
const tickers = new Set();
let tickTimer = null;
export function registerDispatchTicker(fn) {
  tickers.add(fn);
  if (!tickTimer && tickers.size) {
    tickTimer = setInterval(() => {
      if (typeof document !== 'undefined' && document.hidden) return;
      const now = Date.now();
      for (const cb of tickers) cb(now);
    }, 1000);
    tickTimer?.unref?.();
  }
}
export function unregisterDispatchTicker(fn) {
  tickers.delete(fn);
  if (tickTimer && !tickers.size) {
    clearInterval(tickTimer);
    tickTimer = null;
  }
}

const REPORT_LABELS = Object.freeze({
  done: '✓ 已完成',
  need_decision: '◆ 待拍板',
  blocked: '■ 受阻',
  handoff: '↗ 已转交',
  dispatched: '● 执行中',
});

const STATUS_LABELS = Object.freeze({
  queued: '排队中',
  running: '执行中',
  need_decision: '待拍板',
  blocked: '受阻',
  done: '已完成',
  failed: '失败',
  interrupted: '已中断',
  stopped: '已停止',
  handoff: '已转交',
});

const STATUS_MARKS = Object.freeze({
  queued: '◌',
  running: '●',
  need_decision: '◆',
  blocked: '■',
  done: '✓',
  failed: '✕',
  interrupted: '⊘',
  stopped: '⊘',
  handoff: '↗',
});

export function normalizeDispatchStatus(status, reportStatus = '') {
  if (reportStatus === 'blocked' || status === 'blocked') return 'blocked';
  if (reportStatus === 'handoff' || status === 'handoff') return 'handoff';
  if (reportStatus === 'need_decision' || status === 'need_decision') {
    return 'need_decision';
  }
  if (reportStatus === 'dispatched') return 'running';
  if (reportStatus === 'done') return 'done';
  return STATUS_LABELS[status] ? status : 'queued';
}

export function formatDispatchElapsed(ms) {
  const safe = Math.max(0, Number(ms) || 0);
  if (safe >= 60_000) {
    const mins = Math.floor(safe / 60_000);
    const secs = Math.floor((safe % 60_000) / 1000);
    return `${mins}m ${String(secs).padStart(2, '0')}s`;
  }
  return `${(safe / 1000).toFixed(1)}s`;
}

function makeEl(doc, tag, cls, text = '') {
  const el = doc.createElement(tag);
  if (cls) el.className = cls;
  if (text) el.textContent = text;
  return el;
}

function statusText(status, reportStatus = '') {
  const key = normalizeDispatchStatus(status, reportStatus);
  if (reportStatus && REPORT_LABELS[reportStatus] && key !== 'queued') {
    return REPORT_LABELS[reportStatus];
  }
  const mark = STATUS_MARKS[key] || '◌';
  return `${mark} ${STATUS_LABELS[key] || key}`;
}

function allStatusClasses() {
  return Object.keys(STATUS_LABELS).map((s) => `status-${s}`);
}

function goalPreview(goal) {
  const text = String(goal || '');
  if (text.length <= GOAL_COLLAPSE_CHARS) return text;
  return text.slice(0, GOAL_COLLAPSE_CHARS).trimEnd() + '…';
}

const FENCE_DELIMITER_RE = /^\s{0,3}(?:`{3,}|~{3,})[^\n]*$/gm;
const TABLE_DELIMITER_RE =
  /^\s*\|?\s*:?-{3,}:?\s*\|(?:\s*:?-{3,}:?\s*\|?)*\s*$/gm;
const THEMATIC_BREAK_RE =
  /^\s{0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$/gm;
const LIST_PREFIX_RE =
  /^[\s>]*(?:[-*+]|\d{1,9}[.)])[ \t]+(?:\[[ xX]\][ \t]+)?/gm;
const TABLE_ROW_RE = /^\s*\|(.*)\|\s*$/gm;

function tableCellsToText(_, cells) {
  return ' ' + cells.replace(/\s*\|\s*/g, ' ') + ' ';
}

function plainSnippet(text, maxChars = PREVIEW_SNIPPET_CHARS) {
  const cleaned = String(text || '')
    .replace(/<!--[\s\S]*?-->/g, ' ')
    .replace(FENCE_DELIMITER_RE, ' ')
    .replace(TABLE_DELIMITER_RE, ' ')
    .replace(THEMATIC_BREAK_RE, ' ')
    .replace(TABLE_ROW_RE, tableCellsToText)
    .replace(LIST_PREFIX_RE, '')
    .replace(/!?\[([^\]]*)\]\((?:[^()]|\([^()]*\))*\)/g, '$1')
    .replace(/<[^>\n]+>/g, ' ')
    .replace(/^\s{0,3}#{1,6}\s+/gm, '')
    .replace(/^\s{0,3}>\s?/gm, '')
    .replace(/(\*\*|__|~~)(?=\S)([\s\S]*?\S)\1/g, '$2')
    .replace(/(^|\W)_(?=\S)([^_\n]*?\S)_(?=\W|$)/g, '$1$2')
    .replace(/\*(?=\S)([^*\n]*?\S)\*/g, '$1')
    .replace(/[`]/g, '')
    .replace(/\s+/g, ' ')
    .trim();
  return cleaned.length > maxChars
    ? cleaned.slice(0, maxChars).trimEnd() + '…'
    : cleaned;
}

function fetchDetailOnce(api, threadKey, taskId) {
  const cached = detailCache.get(taskId);
  if (cached) {
    detailCache.delete(taskId);
    detailCache.set(taskId, cached);
    return cached;
  }
  const url =
    '/api/threads/' +
    encodeURIComponent(threadKey) +
    '/tasks/' +
    encodeURIComponent(taskId);
  const pending = Promise.resolve()
    .then(() => api(url))
    .then((r) => (r && r.ok ? r.json() : null))
    .then((data) => {
      if (!data || !data.ok) {
        detailCache.delete(taskId);
        return null;
      }
      return data;
    })
    .catch(() => {
      detailCache.delete(taskId);
      return null;
    });
  detailCache.set(taskId, pending);
  while (detailCache.size > DETAIL_CACHE_MAX) {
    detailCache.delete(detailCache.keys().next().value);
  }
  return pending;
}

export function clearDispatchDetailCache() {
  detailCache.clear();
}

export function summarizeStepActivity(payload = {}) {
  const tools = Array.isArray(payload.tools) ? payload.tools : [];
  const lastTool = tools.length ? tools[tools.length - 1] : null;
  const stepNum = Number(payload.step) || 0;
  const prefix = stepNum > 0 ? `Step ${stepNum}` : '执行中';
  if (lastTool) {
    const name = String(lastTool.name || 'tool').trim();
    const args = String(lastTool.args_summary || '').trim().replace(/\s+/g, ' ');
    const clip = args.length > 72 ? `${args.slice(0, 72)}…` : args;
    return `${prefix} · ${name}${clip ? ` ${clip}` : ''}`;
  }
  const status = String(payload.status || '').trim();
  if (status === 'running') return `${prefix} · 正在思考与执行…`;
  if (status === 'ok' || status === 'done') return `${prefix} · 整理结果中…`;
  return `${prefix} · 正在执行…`;
}

export class DispatchCard {
  constructor(doc, hooks = {}) {
    this.doc = doc;
    this.hooks = hooks;
    this.detailLoaded = false;
    this.detailRequested = false;
    this.disposed = false;
    this.open = true;
    this.goalBodyOpen = true;
    this.userToggled = false;
    this.goalExpanded = false;
    this.extraExpanded = false;
    this._mdViews = {};
    this._mdSource = {};
    this._tick = (now) => this.renderDuration(now);
    this.state = {
      taskId: '',
      threadKey: '',
      specialist: '',
      sender: 'main',
      mode: '',
      status: 'queued',
      reportStatus: '',
      goal: '',
      files: [],
      constraints: '',
      acceptance: '',
      truncated: false,
      promptTruncated: false,
      createdAt: '',
      startedAt: '',
      pausedAt: '',
      pausedMs: 0,
      updatedAt: '',
      finishedAt: '',
      summary: '',
      queuePosition: 0,
      aheadCount: 0,
      busyElsewhere: false,
      runningPreview: '',
      activity: '',
    };

    this.root = makeEl(doc, 'section', 'dispatch-card');
    this.root.dataset.status = 'queued';
    this.root.setAttribute('aria-label', '分身派单卡片');

    const cardId = ++dispatchCardSeq;
    this.head = makeEl(doc, 'div', 'dispatch-head');
    this.headToggle = makeEl(doc, 'button', 'dispatch-head-toggle');
    this.headToggle.type = 'button';
    this.headToggle.setAttribute('aria-expanded', 'true');
    this.headToggle.title = '折叠或展开派单卡片';
    this.chevron = makeEl(doc, 'span', 'dispatch-chevron', '▾');
    this.chevron.setAttribute('aria-hidden', 'true');
    this.avatarEl = makeEl(doc, 'span', 'dispatch-avatar', '·');
    this.avatarEl.setAttribute('aria-hidden', 'true');
    this.routeEl = makeEl(doc, 'span', 'dispatch-route');
    this.modeEl = makeEl(doc, 'span', 'dispatch-mode');
    this.statusEl = makeEl(doc, 'span', 'dispatch-status badge');
    this.statusEl.setAttribute('role', 'status');
    this.previewEl = makeEl(doc, 'span', 'dispatch-preview hidden');
    this.durationEl = makeEl(doc, 'span', 'dispatch-duration muted', '—');
    this.headToggle.append(
      this.chevron,
      this.avatarEl,
      this.routeEl,
      this.modeEl,
      this.statusEl,
      this.previewEl,
      this.durationEl,
    );
    this.headToggle.onclick = () => {
      this.userToggled = true;
      const apply = () => this.setOpen(!this.open);
      if (this.hooks.onPreserveAnchor) {
        this.hooks.onPreserveAnchor(apply);
      } else {
        apply();
      }
    };
    this.switchBtn = makeEl(doc, 'button', 'btn ghost sm dispatch-switch-btn');
    this.switchBtn.type = 'button';
    this.switchBtn.setAttribute('aria-label', '切换到该分身');
    this.switchIcon = makeEl(doc, 'span', 'dispatch-btn-icon');
    this.switchIcon.textContent = '↗';
    this.switchIcon.setAttribute('aria-hidden', 'true');
    this.switchLabel = makeEl(doc, 'span', '', '切换到该分身');
    this.switchBtn.append(this.switchIcon, this.switchLabel);
    this.switchBtn.onclick = () => {
      this.hooks.onSwitch?.(this.state.specialist);
    };
    this.stopBtn = makeEl(
      doc,
      'button',
      'btn danger sm dispatch-stop-btn hidden',
      '⏹ 停止',
    );
    this.stopBtn.type = 'button';
    this.stopBtn.title = '只停止该分身任务（不影响同卡其他任务，文件改动不丢失）';
    this.stopBtn.setAttribute('aria-label', '停止该分身任务');
    this.stopBtn.onclick = (e) => {
      e?.stopPropagation?.();
      const key = normalizeDispatchStatus(this.state.status, this.state.reportStatus);
      if (this.state.taskId && canStopTask(key)) {
        this.hooks.onStopTask?.(this.state.taskId);
      }
    };
    this.head.append(this.headToggle, this.stopBtn, this.switchBtn);

    this.subEl = makeEl(doc, 'div', 'dispatch-sub hidden');
    this.subDot = makeEl(doc, 'span', 'dispatch-sub-dot');
    this.subDot.setAttribute('aria-hidden', 'true');
    this.subText = makeEl(doc, 'span', 'dispatch-sub-text');
    this.subEl.append(this.subDot, this.subText);

    this.body = makeEl(doc, 'div', 'dispatch-body');
    this.body.setAttribute('id', `dispatch-body-${cardId}`);
    this.goalSec = makeEl(doc, 'div', 'dispatch-sec dispatch-goal-sec');
    this.goalSec.append(makeEl(doc, 'div', 'dispatch-label', '目标'));
    this.goalEl = makeEl(doc, 'div', 'dispatch-text dispatch-goal dispatch-md');
    this.goalToggle = makeEl(
      doc,
      'button',
      'btn ghost sm dispatch-goal-toggle hidden',
      '展开完整目标',
    );
    this.goalToggle.type = 'button';
    this.goalToggle.setAttribute('aria-expanded', 'false');
    this.goalToggle.onclick = () => {
      void this.toggleGoal();
    };
    this.goalSec.append(this.goalEl, this.goalToggle);

    this.filesSec = makeEl(doc, 'div', 'dispatch-sec dispatch-files-sec');
    this.filesSec.append(makeEl(doc, 'div', 'dispatch-label', '文件'));
    this.filesEl = makeEl(doc, 'div', 'dispatch-chips');
    this.filesSec.append(this.filesEl);

    this.extraSec = makeEl(doc, 'div', 'dispatch-sec dispatch-extra-sec');
    this.extraToggle = makeEl(
      doc,
      'button',
      'dispatch-extra-toggle',
      '',
    );
    this.extraToggle.type = 'button';
    this.extraToggle.setAttribute('aria-expanded', 'false');
    this.extraChev = makeEl(doc, 'span', 'dispatch-extra-chev');
    this.extraChev.textContent = '▸';
    this.extraChev.setAttribute('aria-hidden', 'true');
    this.extraLabel = makeEl(doc, 'span', '', '约束与验收');
    this.extraToggle.append(this.extraChev, this.extraLabel);
    this.extraToggle.onclick = () => {
      this.extraExpanded = !this.extraExpanded;
      this.renderExtra();
    };
    this.extraPanel = makeEl(doc, 'div', 'dispatch-extra-panel hidden');
    this.consSec = makeEl(doc, 'div', 'dispatch-sec');
    this.consSec.append(makeEl(doc, 'div', 'dispatch-label', '约束'));
    this.consEl = makeEl(doc, 'div', 'dispatch-text dispatch-md');
    this.consSec.append(this.consEl);
    this.accSec = makeEl(doc, 'div', 'dispatch-sec');
    this.accSec.append(makeEl(doc, 'div', 'dispatch-label', '验收标准'));
    this.accEl = makeEl(doc, 'div', 'dispatch-text dispatch-md');
    this.accSec.append(this.accEl);
    this.extraPanel.append(this.consSec, this.accSec);
    this.extraSec.append(this.extraToggle, this.extraPanel);

    this.body.append(this.goalSec, this.filesSec, this.extraSec);

    this.foot = makeEl(doc, 'div', 'dispatch-foot hidden');
    this.foot.setAttribute('id', `dispatch-foot-${cardId}`);
    this.headToggle.setAttribute(
      'aria-controls',
      `dispatch-body-${cardId} dispatch-foot-${cardId}`,
    );
    this.footTools = makeEl(doc, 'div', 'dispatch-foot-tools');
    this.goalBodyBtn = makeEl(
      doc,
      'button',
      'btn ghost sm dispatch-goal-body-btn hidden',
      '查看目标与约束',
    );
    this.goalBodyBtn.type = 'button';
    this.goalBodyBtn.onclick = () => {
      this.goalBodyOpen = !this.goalBodyOpen;
      this.renderBody();
      this.renderFoot();
    };
    this.footTools.append(this.goalBodyBtn);
    this.summaryEl = makeEl(doc, 'div', 'dispatch-summary dispatch-md');
    this.foot.append(this.footTools, this.summaryEl);

    this.root.append(this.head, this.subEl, this.body, this.foot);
    this.render();
  }

  update(patch = {}, hooks = null) {
    if (this.disposed) return;
    if (hooks) this.hooks = hooks;
    const prevStatus = normalizeDispatchStatus(
      this.state.status,
      this.state.reportStatus,
    );
    const next = { ...this.state, ...patch };
    if (patch.dispatch && typeof patch.dispatch === 'object') {
      const d = patch.dispatch;
      next.goal = d.goal ?? next.goal;
      next.files = Array.isArray(d.files) ? d.files : next.files;
      next.constraints = d.constraints ?? next.constraints;
      next.acceptance = d.acceptance ?? next.acceptance;
      next.mode = d.mode ?? next.mode;
      next.truncated = Boolean(d.truncated);
    }
    let nextStatus = normalizeDispatchStatus(next.status, next.reportStatus);
    // Guard against late queued/running events clobbering terminal or
    // paused (need_decision/blocked) states unless explicitly resumed.
    const lockedPrev = TERMINAL.has(prevStatus) || prevStatus === 'need_decision' || prevStatus === 'blocked';
    if (
      (nextStatus === 'queued' || nextStatus === 'running') &&
      lockedPrev &&
      !patch.allowResume
    ) {
      nextStatus = prevStatus;
    }
    if (nextStatus === 'running' && !TERMINAL.has(prevStatus)) {
      if (!next.startedAt) {
        next.startedAt =
          patch.startedAt ||
          patch.updatedAt ||
          (prevStatus !== 'running' ? new Date().toISOString() : '');
      }
    }
    if (nextStatus === 'need_decision' && prevStatus !== 'need_decision') {
      next.pausedAt =
        patch.pausedAt ||
        patch.updatedAt ||
        next.updatedAt ||
        new Date().toISOString();
    }
    if (prevStatus === 'need_decision' && nextStatus === 'running') {
      const pausedStart = Date.parse(this.state.pausedAt || '');
      const resumedAt = Date.parse(
        patch.resumedAt || patch.updatedAt || new Date().toISOString(),
      );
      if (Number.isFinite(pausedStart) && Number.isFinite(resumedAt)) {
        next.pausedMs =
          (Number(this.state.pausedMs) || 0) +
          Math.max(0, resumedAt - pausedStart);
      }
      next.pausedAt = '';
      if (patch.startedAt === undefined) {
        next.startedAt = this.state.startedAt;
      }
    }
    if (TERMINAL.has(nextStatus) && !TERMINAL.has(prevStatus)) {
      next.finishedAt =
        patch.finishedAt ||
        patch.completedAt ||
        patch.updatedAt ||
        next.updatedAt ||
        new Date().toISOString();
      const pausedStart = Date.parse(this.state.pausedAt || '');
      const finished = Date.parse(next.finishedAt);
      if (Number.isFinite(pausedStart) && Number.isFinite(finished)) {
        next.pausedMs =
          (Number(this.state.pausedMs) || 0) +
          Math.max(0, finished - pausedStart);
      }
      next.pausedAt = '';
    }
    if (nextStatus !== 'queued') {
      next.queuePosition = 0;
      next.aheadCount = 0;
    }
    if (!this.userToggled) {
      const hadSummary = Boolean(String(this.state.summary || '').trim());
      const hasSummary = Boolean(String(next.summary || '').trim());
      if (
        nextStatus !== prevStatus ||
        (TERMINAL.has(nextStatus) && hasSummary && !hadSummary)
      ) {
        const layout = planDispatchCardLayout({
          status: nextStatus,
          hasSummary,
        });
        this.open = layout.cardOpen;
        this.goalBodyOpen = layout.goalOpen;
      }
    }
    next.status = nextStatus;
    this.state = next;
    this.render();
  }

  setOpen(open) {
    if (this.disposed) return;
    this.open = Boolean(open);
    this.syncOpenState();
  }

  syncOpenState() {
    this.headToggle.setAttribute('aria-expanded', String(this.open));
    this.chevron.textContent = this.open ? '▾' : '▸';
    this.root.classList.toggle('is-collapsed', !this.open);
    this.previewEl.classList.toggle('hidden', this.open);
    this.renderSub();
    this.renderBody();
    this.renderFoot();
  }

  dispose() {
    this.disposed = true;
    unregisterDispatchTicker(this._tick);
    for (const key of Object.keys(this._mdViews)) {
      this._mdViews[key]?.dispose();
      this._mdViews[key] = null;
    }
    this._mdSource = {};
  }

  syncMarkdown(key, host, text) {
    if (this.disposed) return;
    const source = String(text || '');
    if (this._mdSource[key] === source) return;
    this._mdSource[key] = source;
    const prev = this._mdViews[key] || null;
    if (!source.trim()) {
      if (prev) {
        prev.dispose();
        this._mdViews[key] = null;
      }
      host.replaceChildren();
      return;
    }
    const view = prev || new MarkdownStreamView(this.doc, host, {
      onPreserveAnchor: (fn) => (
        this.hooks.onPreserveAnchor ? this.hooks.onPreserveAnchor(fn) : fn()
      ),
    });
    this._mdViews[key] = view;
    view.finish(source);
  }

  durationText(now = Date.now()) {
    const {
      status, reportStatus, createdAt, startedAt, updatedAt,
      finishedAt, completedAt,
    } = this.state;
    const key = normalizeDispatchStatus(status, reportStatus);
    if (key === 'queued') {
      return '—';
    }
    const start = Date.parse(startedAt || (TERMINAL.has(key) ? createdAt : ''));
    if (!Number.isFinite(start)) {
      return '—';
    }
    const pausedMs = Number(this.state.pausedMs) || 0;
    const end = TERMINAL.has(key)
      ? Date.parse(finishedAt || completedAt || updatedAt)
      : now;
    if (!Number.isFinite(end)) {
      return '—';
    }
    return formatDispatchElapsed(Math.max(0, end - start - pausedMs));
  }

  tickDuration(now = Date.now()) {
    this.renderDuration(now);
  }

  setActivity(text, nowIso = '') {
    if (this.disposed) return;
    const next = String(text || '').slice(0, 160);
    if (this.state.status === 'queued') {
      this.update({ status: 'running', startedAt: nowIso || undefined });
    }
    if (this.state.activity === next) return;
    this.state.activity = next;
    this.renderSub();
  }

  setQueueInfo(info = {}) {
    if (this.disposed) return;
    this.state = { ...this.state, ...info };
    this.renderSub();
  }

  async toggleGoal() {
    if (this.disposed) return;
    const s = this.state;
    const needDetail =
      !this.goalExpanded &&
      (s.truncated || s.promptTruncated) &&
      !this.detailLoaded &&
      !this.detailRequested &&
      typeof this.hooks.api === 'function' &&
      Boolean(s.taskId);
    if (needDetail) {
      this.detailRequested = true;
      this.renderGoal();
      const tk = this.hooks.threadKey?.() || s.threadKey;
      const data = await fetchDetailOnce(this.hooks.api, tk, s.taskId);
      if (this.disposed) return;
      if (data && data.ok) {
        this.detailLoaded = true;
        if (data.dispatch) {
          this.state = { ...this.state, ...data.dispatch };
        }
        this.state.truncated = Boolean(data.dispatch?.truncated);
        this.state.promptTruncated = Boolean(data.prompt_truncated);
        this.update({
          summary: data.summary || s.summary,
          reportStatus: data.report_status || s.reportStatus,
          status: data.status || s.status,
          updatedAt: data.updated_at || s.updatedAt,
        });
        if (s.status === 'queued' && Number(data.ahead_count) > 0) {
          this.setQueueInfo({
            aheadCount: Number(data.ahead_count) || 0,
            queuePosition: Number(data.queue_position) || 0,
            busyElsewhere: Boolean(data.busy_elsewhere),
            runningPreview: data.running_preview || '',
          });
        }
      } else {
        this.detailRequested = false;
        this.hooks.onError?.('加载完整任务书失败，请重试');
      }
    }
    const apply = () => {
      this.goalExpanded = !this.goalExpanded;
      this.render();
    };
    if (this.hooks.onPreserveAnchor) {
      this.hooks.onPreserveAnchor(apply);
    } else {
      apply();
    }
  }

  renderDuration(now = Date.now()) {
    if (this.disposed) {
      unregisterDispatchTicker(this._tick);
      return;
    }
    const {
      status, reportStatus, createdAt, startedAt, updatedAt, finishedAt,
    } = this.state;
    const pausedMs = Number(this.state.pausedMs) || 0;
    const key = normalizeDispatchStatus(status, reportStatus);
    if (key === 'queued') {
      this.durationEl.textContent = '—';
      this.durationEl.title = '尚未开始执行';
      unregisterDispatchTicker(this._tick);
      return;
    }
    const startRaw = startedAt || (TERMINAL.has(key) ? createdAt : '');
    const start = Date.parse(startRaw);
    if (!Number.isFinite(start)) {
      this.durationEl.textContent = '—';
      unregisterDispatchTicker(this._tick);
      return;
    }
    if (TERMINAL.has(key)) {
      unregisterDispatchTicker(this._tick);
      const end = Date.parse(finishedAt || updatedAt);
      if (!Number.isFinite(end)) {
        this.durationEl.textContent = '—';
        return;
      }
      this.durationEl.textContent = formatDispatchElapsed(
        Math.max(0, end - start - pausedMs),
      );
      this.durationEl.title = startedAt
        ? '实际执行耗时（不含排队）'
        : '任务总耗时';
      return;
    }
    if (key === 'running') {
      registerDispatchTicker(this._tick);
      this.durationEl.textContent = formatDispatchElapsed(
        Math.max(0, now - start - pausedMs),
      );
      this.durationEl.title = '已执行时长';
    } else {
      unregisterDispatchTicker(this._tick);
      const end = Date.parse(this.state.pausedAt || updatedAt);
      this.durationEl.textContent = Number.isFinite(end)
        ? formatDispatchElapsed(Math.max(0, end - start - pausedMs))
        : formatDispatchElapsed(Math.max(0, now - start - pausedMs));
    }
  }

  renderSub() {
    const { status, reportStatus, aheadCount, busyElsewhere, runningPreview, activity, specialist } =
      this.state;
    const key = normalizeDispatchStatus(status, reportStatus);
    let text = '';
    if (key === 'queued') {
      if (aheadCount > 0) {
        const pos = Math.max(1, aheadCount - (runningPreview ? 1 : 0));
        text =
          aheadCount === 1
            ? `排队第 1 位 · 前面 1 个任务执行中`
            : `排队第 ${pos} 位 · 前面还有 ${aheadCount} 个任务`;
        if (runningPreview) {
          const short =
            runningPreview.length > 44
              ? `${runningPreview.slice(0, 44)}…`
              : runningPreview;
          text += busyElsewhere ? `（${specialist} 正忙别卡：${short}）` : `（正在执行：${short}）`;
        }
      } else {
        text = `等待 ${specialist || '分身'} 接单…`;
      }
    } else if (key === 'running') {
      text = activity || '正在执行…';
    } else if (key === 'stopped') {
      text = `已停止 ${specialist || '分身'} · 文件改动保留在分身工作树`;
    }
    this.subEl.classList.toggle('hidden', !this.open || !text);
    this.subText.textContent = text;
  }

  renderGoal() {
    const { goal, truncated } = this.state;
    const collapsible =
      truncated ||
      this.state.promptTruncated ||
      String(goal || '').length > GOAL_COLLAPSE_CHARS;
    const clipped = collapsible && !this.goalExpanded;
    const shown = clipped ? goalPreview(goal) : goal;
    this.syncMarkdown(
      'goal',
      this.goalEl,
      clipped ? smoothStreamingText(shown) : shown,
    );
    this.goalToggle.classList.toggle('hidden', !collapsible);
    this.goalToggle.textContent = this.goalExpanded
      ? '收起目标'
      : this.detailRequested && !this.detailLoaded
        ? '加载中…'
        : '展开完整目标';
    this.goalToggle.setAttribute('aria-expanded', String(this.goalExpanded));
  }

  renderExtra() {
    const { constraints, acceptance } = this.state;
    const hasCons = Boolean(String(constraints || '').trim());
    const hasAcc = Boolean(String(acceptance || '').trim());
    const count = (hasCons ? 1 : 0) + (hasAcc ? 1 : 0);
    this.extraSec.classList.toggle('hidden', count === 0);
    this.consSec.classList.toggle('hidden', !hasCons);
    this.accSec.classList.toggle('hidden', !hasAcc);
    this.extraLabel.textContent = count ? `约束与验收（${count}）` : '约束与验收';
    this.extraPanel.classList.toggle('hidden', !this.extraExpanded);
    this.extraToggle.setAttribute('aria-expanded', String(this.extraExpanded));
  }

  renderBody() {
    const { goal, files, constraints, acceptance } = this.state;
    const hasGoal = Boolean(String(goal || '').trim());
    const fileList = Array.isArray(files) ? files : [];
    const hasCons = Boolean(String(constraints || '').trim());
    const hasAcc = Boolean(String(acceptance || '').trim());
    this.goalSec.classList.toggle('hidden', !hasGoal);
    this.renderGoal();

    const sig = JSON.stringify(fileList);
    if (sig !== this._filesSig) {
      this._filesSig = sig;
      const chips = fileList.map((file) => {
        const chip = makeEl(this.doc, 'button', 'dispatch-chip', file);
        chip.type = 'button';
        chip.title = file;
        chip.dataset.file = file;
        chip.setAttribute('aria-label', `打开或复制文件 ${file}`);
        chip.onclick = () => {
          if (this.hooks.onFileChip) {
            this.hooks.onFileChip(file, this.state.taskId);
          } else {
            void copyText(this.doc, file, chip);
          }
        };
        return chip;
      });
      this.filesEl.replaceChildren(...chips);
    }
    this.syncMarkdown('constraints', this.consEl, constraints);
    this.syncMarkdown('acceptance', this.accEl, acceptance);
    this.renderExtra();
    const hasBody = Boolean(hasGoal || fileList.length || hasCons || hasAcc);
    this.body.classList.toggle(
      'hidden',
      !this.open || !this.goalBodyOpen || !hasBody,
    );
    const key = normalizeDispatchStatus(
      this.state.status,
      this.state.reportStatus,
    );
    const showGoalBodyToggle =
      this.open && TERMINAL.has(key) && hasBody;
    this.goalBodyBtn.classList.toggle('hidden', !showGoalBodyToggle);
    this.goalBodyBtn.textContent = this.goalBodyOpen
      ? '收起目标与约束'
      : '查看目标与约束';
    this.goalBodyBtn.setAttribute('aria-expanded', String(this.goalBodyOpen));
  }

  renderFoot() {
    const { summary } = this.state;
    const hasSummary = Boolean(String(summary || '').trim());
    this.syncMarkdown('summary', this.summaryEl, summary);
    this.foot.classList.toggle('hidden', !this.open || !hasSummary);
  }

  render() {
    const {
      specialist,
      sender,
      mode,
      status,
      reportStatus,
      summary,
      goal,
    } = this.state;
    const key = normalizeDispatchStatus(status, reportStatus);
    const from = sender || 'main';
    const who = specialist || '...';
    this.avatarEl.textContent = (who[0] || '?').toUpperCase();
    this.avatarEl.dataset.specialist = who;
    this.root.dataset.status = key;
    this.root.classList.remove(...allStatusClasses());
    this.root.classList.add(`status-${key}`);
    this.routeEl.textContent = `${from} → ${who}`;
    this.modeEl.textContent = mode || '';
    this.modeEl.classList.toggle('hidden', !mode);
    this.statusEl.classList.remove(...allStatusClasses());
    this.statusEl.classList.add(`status-${key}`);
    this.statusEl.textContent = statusText(status, reportStatus);
    this.switchBtn.classList.toggle('hidden', !specialist);
    const stoppable = Boolean(this.state.taskId) && canStopTask(key);
    this.stopBtn.classList.toggle('hidden', !stoppable);
    if (stoppable) {
      this.stopBtn.dataset.stopTask = this.state.taskId;
      this.stopBtn.setAttribute('data-stop-task', this.state.taskId);
    } else {
      delete this.stopBtn.dataset.stopTask;
      this.stopBtn.removeAttribute?.('data-stop-task');
      if (this.stopBtn.attrs) {
        delete this.stopBtn.attrs['data-stop-task'];
      }
    }
    const snippet = plainSnippet(
      String(summary || '').trim() ? summary : goal,
    );
    this.previewEl.textContent = snippet;
    this.previewEl.title = snippet;
    this.syncOpenState();
    this.renderDuration();
  }
}
