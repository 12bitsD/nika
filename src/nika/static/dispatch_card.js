import { copyText } from './controls.js';

const GOAL_COLLAPSE_CHARS = 360;
const DETAIL_CACHE_MAX = 100;
const TERMINAL = new Set(['done', 'failed', 'interrupted', 'stopped', 'handoff']);
const detailCache = new Map();

const REPORT_LABELS = Object.freeze({
  done: '✓ 已完成',
  need_decision: '! 待拍板',
  blocked: '⛔ 受阻',
  handoff: '↪ 已转交',
  dispatched: '⇢ 已派发',
});

const STATUS_LABELS = Object.freeze({
  queued: '⏳ 排队中',
  running: '● 执行中',
  need_decision: '! 待拍板',
  blocked: '⛔ 受阻',
  done: '✓ 已完成',
  failed: '✗ 失败',
  interrupted: '⚠ 已中断',
  stopped: '⏹ 已停止',
  handoff: '↪ 已转交',
});

function makeEl(doc, tag, className, text) {
  const el = doc.createElement(tag);
  if (className) {
    el.className = className;
  }
  if (text !== undefined && text !== null) {
    el.textContent = String(text);
  }
  return el;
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
    const oldest = detailCache.keys().next().value;
    detailCache.delete(oldest);
  }
  return pending;
}

export function clearDispatchDetailCache() {
  detailCache.clear();
}

export class DispatchCard {
  constructor(doc, hooks = {}) {
    this.doc = doc;
    this.hooks = hooks;
    this.goalExpanded = false;
    this.detailLoaded = false;
    this.detailRequested = false;
    this.state = {
      taskId: '',
      threadKey: '',
      specialist: '',
      sender: 'main',
      status: 'queued',
      reportStatus: '',
      summary: '',
      createdAt: '',
      updatedAt: '',
      goal: '',
      files: [],
      constraints: '',
      acceptance: '',
      mode: '',
      truncated: false,
      promptTruncated: false,
    };

    this.root = makeEl(doc, 'section', 'dispatch-card');
    this.head = makeEl(doc, 'div', 'dispatch-head');
    this.routeEl = makeEl(doc, 'span', 'dispatch-route');
    this.modeEl = makeEl(doc, 'span', 'dispatch-mode');
    this.statusEl = makeEl(doc, 'span', 'dispatch-status badge');
    this.durationEl = makeEl(doc, 'span', 'dispatch-duration muted');
    this.switchBtn = makeEl(
      doc,
      'button',
      'ghost-btn sm dispatch-switch-btn',
      '切换到该分身',
    );
    this.switchBtn.type = 'button';
    this.switchBtn.onclick = () => {
      this.hooks.onSwitch?.(this.state.specialist);
    };
    this.head.append(
      this.routeEl,
      this.modeEl,
      this.statusEl,
      this.durationEl,
      this.switchBtn,
    );

    this.body = makeEl(doc, 'div', 'dispatch-body');
    this.goalSec = makeEl(doc, 'div', 'dispatch-sec dispatch-goal-sec');
    this.goalSec.appendChild(makeEl(doc, 'div', 'dispatch-label', '目标'));
    this.goalEl = makeEl(doc, 'div', 'dispatch-text dispatch-goal');
    this.goalToggle = makeEl(doc, 'button', 'ghost-btn sm dispatch-goal-toggle');
    this.goalToggle.type = 'button';
    this.goalToggle.setAttribute('aria-expanded', 'false');
    this.goalToggle.onclick = () => {
      void this.toggleGoal();
    };
    this.goalSec.append(this.goalEl, this.goalToggle);

    this.filesSec = makeEl(doc, 'div', 'dispatch-sec dispatch-files-sec');
    this.filesSec.appendChild(makeEl(doc, 'div', 'dispatch-label', '文件'));
    this.filesEl = makeEl(doc, 'div', 'dispatch-chips');
    this.filesSec.appendChild(this.filesEl);

    this.consSec = makeEl(doc, 'div', 'dispatch-sec dispatch-cons-sec');
    this.consSec.appendChild(makeEl(doc, 'div', 'dispatch-label', '约束'));
    this.consEl = makeEl(doc, 'div', 'dispatch-text dispatch-constraints');
    this.consSec.appendChild(this.consEl);

    this.accSec = makeEl(doc, 'div', 'dispatch-sec dispatch-acc-sec');
    this.accSec.appendChild(makeEl(doc, 'div', 'dispatch-label', '验收'));
    this.accEl = makeEl(doc, 'div', 'dispatch-text dispatch-acceptance');
    this.accSec.appendChild(this.accEl);
    this.body.append(this.goalSec, this.filesSec, this.consSec, this.accSec);

    this.foot = makeEl(doc, 'div', 'dispatch-foot');
    this.reportEl = makeEl(doc, 'span', 'dispatch-report-status');
    this.summaryEl = makeEl(doc, 'div', 'dispatch-summary');
    this.foot.append(this.reportEl, this.summaryEl);
    this.root.append(this.head, this.body, this.foot);
    this._filesSig = '';
  }

  durationText() {
    const { createdAt, updatedAt } = this.state;
    if (!createdAt || !updatedAt) {
      return '';
    }
    const start = Date.parse(createdAt);
    const end = Date.parse(updatedAt);
    if (Number.isNaN(start) || Number.isNaN(end) || end < start) {
      return '';
    }
    return (Math.max(0.1, (end - start) / 1000)).toFixed(1) + 's';
  }

  update(meta = {}) {
    const s = this.state;
    const simple = [
      'taskId', 'threadKey', 'specialist', 'sender', 'status', 'reportStatus',
      'summary', 'createdAt', 'updatedAt',
    ];
    for (const key of simple) {
      if (meta[key] !== undefined && meta[key] !== null && meta[key] !== '') {
        s[key] = String(meta[key]);
      }
    }
    if (meta.promptTruncated !== undefined) {
      s.promptTruncated = Boolean(meta.promptTruncated);
    }
    const d = meta.dispatch;
    if (d && typeof d === 'object') {
      if (d.goal !== undefined) {
        s.goal = String(d.goal || '');
      }
      if (Array.isArray(d.files)) {
        s.files = d.files.map((f) => String(f));
      }
      if (d.constraints !== undefined) {
        s.constraints = String(d.constraints || '');
      }
      if (d.acceptance !== undefined) {
        s.acceptance = String(d.acceptance || '');
      }
      if (d.mode !== undefined) {
        s.mode = String(d.mode || '');
      }
      if (d.truncated !== undefined) {
        s.truncated = Boolean(d.truncated);
      }
    }
    this.render();
  }

  async toggleGoal() {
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
      const tk = this.hooks.threadKey?.() || s.threadKey;
      const data = await fetchDetailOnce(this.hooks.api, tk, s.taskId);
      if (data && data.ok) {
        this.detailLoaded = true;
        this.update({
          dispatch: data.dispatch,
          summary: data.summary || s.summary,
          reportStatus: data.report_status || s.reportStatus,
          status: data.status || s.status,
          updatedAt: data.updated_at || s.updatedAt,
        });
        s.truncated = Boolean(data.dispatch?.truncated);
        s.promptTruncated = Boolean(data.prompt_truncated);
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

  renderGoal() {
    const s = this.state;
    const goal = s.goal;
    const isLong =
      goal.length > GOAL_COLLAPSE_CHARS || s.truncated || s.promptTruncated;
    const collapsed = isLong && !this.goalExpanded;
    const shown = collapsed
      ? goal.slice(0, GOAL_COLLAPSE_CHARS) + (goal.length > GOAL_COLLAPSE_CHARS ? '…' : '')
      : goal;
    if (this.goalEl.textContent !== shown) {
      this.goalEl.textContent = shown;
    }
    this.goalToggle.classList.toggle('hidden', !isLong);
    this.goalToggle.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
    const label = collapsed
      ? (s.truncated || s.promptTruncated ? '展开完整任务书' : '展开目标')
      : '收起目标';
    if (this.goalToggle.textContent !== label) {
      this.goalToggle.textContent = label;
    }
  }

  renderFiles() {
    const files = this.state.files || [];
    const sig = JSON.stringify(files);
    if (sig === this._filesSig) {
      return;
    }
    this._filesSig = sig;
    this.filesSec.classList.toggle('hidden', files.length === 0);
    const chips = files.map((file) => {
      const chip = makeEl(this.doc, 'button', 'dispatch-chip', file);
      chip.type = 'button';
      chip.title = file;
      chip.dataset.file = file;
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

  render() {
    const s = this.state;
    const route = (s.sender || 'main') + ' → ' + (s.specialist || 'peer');
    if (this.routeEl.textContent !== route) {
      this.routeEl.textContent = route;
    }
    this.modeEl.textContent = s.mode || '';
    this.modeEl.classList.toggle('hidden', !s.mode);
    const statusText = STATUS_LABELS[s.status] || s.status;
    if (this.statusEl.textContent !== statusText) {
      this.statusEl.textContent = statusText;
    }
    this.statusEl.className =
      'dispatch-status badge status-' + (s.status || 'queued');
    const dur = this.durationText();
    if (this.durationEl.textContent !== dur) {
      this.durationEl.textContent = dur;
    }
    this.renderGoal();
    this.renderFiles();
    this.consSec.classList.toggle('hidden', !s.constraints);
    if (this.consEl.textContent !== s.constraints) {
      this.consEl.textContent = s.constraints;
    }
    this.accSec.classList.toggle('hidden', !s.acceptance);
    if (this.accEl.textContent !== s.acceptance) {
      this.accEl.textContent = s.acceptance;
    }
    const report =
      REPORT_LABELS[s.reportStatus] ||
      STATUS_LABELS[s.status] ||
      s.reportStatus ||
      s.status;
    const reportText = '回执: ' + report;
    if (this.reportEl.textContent !== reportText) {
      this.reportEl.textContent = reportText;
    }
    this.reportEl.dataset.reportStatus = s.reportStatus || '';
    if (this.summaryEl.textContent !== s.summary) {
      this.summaryEl.textContent = s.summary;
    }
    this.summaryEl.classList.toggle('hidden', !s.summary);
    this.root.classList.toggle('is-terminal', TERMINAL.has(s.status));
  }
}
