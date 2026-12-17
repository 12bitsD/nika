import { escapeHtml } from './escape.js';
import { ToolCard } from './tool_cards.js';

function mergeToolName(prev, delta) {
  const d = String(delta || '');
  if (!prev) {
    return d;
  }
  if (!d || prev.endsWith(d)) {
    return prev;
  }
  if (d.startsWith(prev)) {
    return d;
  }
  return prev + d;
}

function stepSummary(count, label) {
  const unit = count > 1 ? ' steps' : ' step';
  return '▸ ' + String(count) + unit + ' · ' + label;
}

function formatTtft(ms) {
  const sec = Math.max(0, Number(ms) || 0) / 1000;
  return 'TTFT ' + sec.toFixed(1) + 's';
}

function nowMs() {
  return globalThis.performance?.now?.() ?? Date.now();
}

export class TurnSteps {
  constructor(doc) {
    this.doc = doc;
    this.byNum = new Map();
    this.pendingTtft = new Map();
    this.toolByStep = new Map();
    this.settledToolsByStep = new Map();
    this.settled = false;
    this.awaitingResume = false;
    this.deferDom = false;
    this.onPreserveAnchor = null;
    this.rowsRendered = false;
    this.lastNum = 0;
    this.prevLastNum = 0;
    this.lastLabel = '';
    this.attemptByStep = new Map();
    this.phase = 'idle';
    this.phaseSince = 0;
    this.syncPending = false;
    this.activeTool = '';
    this.activeAttempts = 0;
    this.box = doc.createElement('div');
    this.box.className = 'steps-box hidden';
    this.toggle = doc.createElement('button');
    this.toggle.type = 'button';
    this.toggle.className = 'steps-toggle';
    this.toggle.setAttribute('aria-expanded', 'false');
    this.toolbar = doc.createElement('div');
    this.toolbar.className = 'steps-toolbar hidden';
    this.expandAllBtn = doc.createElement('button');
    this.expandAllBtn.type = 'button';
    this.expandAllBtn.className = 'ghost-btn sm steps-expand-all';
    this.expandAllBtn.textContent = '展开全部';
    this.collapseAllBtn = doc.createElement('button');
    this.collapseAllBtn.type = 'button';
    this.collapseAllBtn.className = 'ghost-btn sm steps-collapse-all';
    this.collapseAllBtn.textContent = '收起全部';
    this.toolbar.append(this.expandAllBtn, this.collapseAllBtn);
    this.list = doc.createElement('div');
    this.list.className = 'steps-list hidden';
    const userToggle = (fn) => this.preserveAnchor(fn);
    this.toggle.onclick = () => userToggle(() => this.setListOpen(this.isCollapsed()));
    this.expandAllBtn.onclick = () =>
      userToggle(() => {
        if (this.isCollapsed()) {
          this.setListOpen(true);
        }
        this.setAllCards(true);
      });
    this.collapseAllBtn.onclick = () => userToggle(() => this.setAllCards(false));
    this.box.append(this.toggle, this.toolbar, this.list);
  }

  preserveAnchor(fn) {
    if (this.onPreserveAnchor) {
      this.onPreserveAnchor(fn);
    } else {
      fn();
    }
  }

  isCollapsed() {
    return this.list.classList.contains('hidden');
  }

  setListOpen(open) {
    this.list.classList.toggle('hidden', !open);
    this.toolbar.classList.toggle('hidden', !open);
    this.toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (open) {
      this.render();
    }
  }

  setAllCards(open) {
    if (!this.rowsRendered) {
      this.render();
    }
    for (const info of this.byNum.values()) {
      if (!info.cards) {
        continue;
      }
      for (const card of info.cards.values()) {
        card.userToggled = true;
        card.setOpen(open);
      }
    }
  }

  rowHtml(info, isLast) {
    const mark = this.settled
      ? '<span class="ok">✓</span> '
      : '<span class="running">●</span> ';
    const prefix = isLast ? '└─ ' : '├─ ';
    return prefix + mark + escapeHtml(info.label);
  }

  hasTools(stepNum) {
    const settled = this.settledToolsByStep.get(stepNum);
    if (settled && settled.length) {
      return true;
    }
    return Boolean(this.toolByStep.get(stepNum)?.size);
  }

  syncCard(info, idx, tool) {
    let card = info.cards.get(idx);
    if (!card) {
      card = new ToolCard(this.doc);
      info.cards.set(idx, card);
      info.cardsEl.appendChild(card.root);
    }
    card.update(tool);
  }

  ensureCards(info) {
    if (!info.row) {
      return;
    }
    if (!info.cardsEl) {
      info.row.textContent = '';
      info.prefixEl = this.doc.createElement('span');
      info.prefixEl.className = 'step-prefix';
      info.prefixEl.textContent = info.isLast ? '└─ ' : '├─ ';
      info.markEl = this.doc.createElement('span');
      info.markEl.className = this.settled ? 'ok' : 'running';
      info.markEl.textContent = this.settled ? '✓ ' : '● ';
      info.labelEl = this.doc.createElement('span');
      info.labelEl.className = 'step-label';
      info.labelEl.textContent = info.label;
      info.cardsEl = this.doc.createElement('div');
      info.cardsEl.className = 'step-cards';
      info.cards = new Map();
      info.row.append(
        info.prefixEl,
        info.markEl,
        info.labelEl,
        info.cardsEl,
      );
    }
    const settled = this.settledToolsByStep.get(info.stepNum);
    if (settled && settled.length) {
      settled.forEach((tool, pos) => {
        const idx = tool.index != null ? Number(tool.index) : pos;
        this.syncCard(info, idx, tool);
      });
      return;
    }
    const streaming = this.toolByStep.get(info.stepNum);
    if (streaming) {
      for (const [idx, c] of streaming) {
        this.syncCard(info, idx, {
          index: idx,
          name: c.name,
          args_summary: c.summary,
        });
      }
    }
  }

  writeRow(info, isLast) {
    info.isLast = isLast;
    const html = this.rowHtml(info, isLast);
    if (!info.row && !this.isCollapsed()) {
      info.row = this.doc.createElement('div');
      info.row.className = 'step-row';
      this.list.appendChild(info.row);
    }
    if (info.cardsEl) {
      const prefix = isLast ? '└─ ' : '├─ ';
      if (info.prefixEl.textContent !== prefix) {
        info.prefixEl.textContent = prefix;
      }
      const markCls = this.settled ? 'ok' : 'running';
      const markTxt = this.settled ? '✓ ' : '● ';
      if (info.markEl.className !== markCls) {
        info.markEl.className = markCls;
      }
      if (info.markEl.textContent !== markTxt) {
        info.markEl.textContent = markTxt;
      }
      if (info.labelEl.textContent !== info.label) {
        info.labelEl.textContent = info.label;
      }
      info.html = html;
    } else if (info.html !== html) {
      info.html = html;
      if (info.row) {
        info.row.innerHTML = html;
      }
    }
    if (info.row && this.hasTools(info.stepNum)) {
      this.ensureCards(info);
    }
  }

  render() {
    if (this.isCollapsed()) {
      return;
    }
    const entries = [...this.byNum.values()];
    const lastIdx = entries.length - 1;
    if (!this.rowsRendered) {
      const html = entries
        .map((info, i) => {
          info.html = this.rowHtml(info, i === lastIdx);
          info.isLast = i === lastIdx;
          return '<div class="step-row">' + info.html + '</div>';
        })
        .join('');
      this.list.innerHTML = html;
      if (this.list.children.length !== entries.length) {
        this.list.innerHTML = '';
        for (const info of entries) {
          const row = this.doc.createElement('div');
          row.className = 'step-row';
          row.innerHTML = info.html;
          this.list.appendChild(row);
        }
      }
      entries.forEach((info, i) => {
        info.row = this.list.children[i] || null;
        if (this.hasTools(info.stepNum)) {
          this.ensureCards(info);
        }
      });
      this.rowsRendered = true;
      return;
    }
    entries.forEach((info, i) => this.writeRow(info, i === lastIdx));
  }

  renderIncremental(stepNum) {
    if (this.deferDom || this.isCollapsed()) {
      return;
    }
    if (!this.rowsRendered) {
      this.render();
      return;
    }
    const info = this.byNum.get(stepNum);
    if (info) {
      this.writeRow(info, stepNum === this.lastNum);
    }
    const prev = this.byNum.get(this.prevLastNum);
    if (prev && this.prevLastNum !== this.lastNum) {
      this.writeRow(prev, false);
    }
  }

  ensureRow(stepNum) {
    const existing = this.byNum.get(stepNum);
    if (existing) {
      return existing;
    }
    if (stepNum >= this.lastNum) {
      this.prevLastNum = this.lastNum;
      this.lastNum = stepNum;
    }
    const info = {
      row: null,
      stepNum,
      isLast: stepNum >= this.lastNum,
      settled: false,
      label: 'step ' + String(stepNum) + ' · running',
      baseLabel: 'step ' + String(stepNum) + ' · running',
      ttftMs: null,
      waitingSince: 0,
    };
    this.byNum.set(stepNum, info);
    return info;
  }

  toolNames(stepNum, payload) {
    let calls = this.toolByStep.get(stepNum);
    if (!calls) {
      calls = new Map();
      this.toolByStep.set(stepNum, calls);
    }
    const idx = Number(payload.index) || 0;
    const prev = calls.get(idx) || { name: '', summary: '' };
    const name = mergeToolName(prev.name, payload.name) || '…';
    const summary = payload.args_summary || prev.summary || '';
    calls.set(idx, { name, summary });
    return [...calls.values()]
      .map((c) => (c.summary ? c.name + ' ' + c.summary : c.name))
      .join(', ');
  }

  formatTools(tools) {
    return (tools || [])
      .map((t) => {
        let mark = '';
        if (t.done || t.is_error !== undefined) {
          mark = t.is_error ? '✗ ' : '✓ ';
        }
        const sum = t.args_summary ? ' ' + t.args_summary : '';
        const dur = t.duration_ms != null
          ? ' (' + (Math.max(0.1, t.duration_ms / 1000)).toFixed(1) + 's)'
          : '';
        return mark + (t.name || '…') + sum + dur;
      })
      .join(', ');
  }

  labelFor(stepNum, payload) {
    if (Number(payload.attempt) > 1) {
      const cur = this.attemptByStep.get(stepNum) || 1;
      this.attemptByStep.set(stepNum, Math.max(cur, Number(payload.attempt)));
    }
    if (payload.status === 'retry') {
      const prev = this.attemptByStep.get(stepNum) || 1;
      const attempt = Math.max(prev, Number(payload.attempt) || prev + 1);
      this.attemptByStep.set(stepNum, attempt);
      return 'step ' + String(stepNum) + ' · 第 ' + attempt + ' 次重试';
    }
    if (Array.isArray(payload.tools) && payload.tools.length) {
      return 'tool_call: ' + this.formatTools(payload.tools);
    }
    if (payload.channel === 'tool_call') {
      return 'tool_call: ' + this.toolNames(stepNum, payload);
    }
    const calls = this.toolByStep.get(stepNum);
    if (calls?.size) {
      return 'tool_call: ' + [...calls.values()]
        .map((c) => (c.summary ? c.name + ' ' + c.summary : c.name))
        .join(', ');
    }
    const attempts = this.attemptByStep.get(stepNum) || 0;
    if (attempts > 1) {
      return 'step ' + String(stepNum) + ' · 等待首字（第 ' + attempts + ' 次重试）';
    }
    const status = payload.status || 'running';
    return 'step ' + String(stepNum) + ' · ' + status;
  }

  notePhase(phase, since) {
    if (this.settled || this.awaitingResume) {
      return;
    }
    const changed = this.phase !== phase;
    this.phase = phase;
    if (changed || !this.phaseSince) {
      this.phaseSince = since || nowMs();
    } else if (since && since > this.phaseSince) {
      this.phaseSince = since;
    }
  }

  setSyncPending(flag) {
    const next = Boolean(flag);
    if (this.syncPending === next) {
      return;
    }
    this.syncPending = next;
    if (this.settled || !this.byNum.size) {
      return;
    }
    if (next) {
      this.toggle.textContent = stepSummary(
        this.byNum.size,
        '连接中断，待重连同步…',
      );
      return;
    }
    const info = this.byNum.get(this.lastNum);
    this.lastLabel = info?.label || this.lastLabel;
    this.toggle.textContent = stepSummary(this.byNum.size, this.lastLabel);
  }

  tickStopwatch(now) {
    if (
      this.settled
      || this.awaitingResume
      || this.syncPending
      || !this.byNum.size
      || this.phase !== 'tool'
    ) {
      return;
    }
    const sec = (Math.max(0, now - (this.phaseSince || now)) / 1000).toFixed(1);
    const label = `step ${this.lastNum} · 执行工具 ${this.activeTool} ${sec}s…`;
    const next = stepSummary(this.byNum.size, label);
    if (this.toggle.textContent !== next) {
      this.toggle.textContent = next;
    }
  }

  resetForResume() {
    this.awaitingResume = false;
    this.byNum.clear();
    this.toolByStep.clear();
    this.settledToolsByStep.clear();
    this.attemptByStep.clear();
    this.pendingTtft.clear();
    this.phase = 'idle';
    this.phaseSince = 0;
    this.activeTool = '';
    this.activeAttempts = 0;
    this.rowsRendered = false;
    this.lastNum = 0;
    this.prevLastNum = 0;
    this.list.innerHTML = '';
  }

  record(payload, { live = true } = {}) {
    if (this.awaitingResume) {
      this.resetForResume();
    }
    const stepNum = Number(payload.step) || this.byNum.size + 1;
    const isEmptyArg =
      payload.channel === 'tool_call' &&
      !payload.name &&
      this.toolByStep.has(stepNum);
    if (isEmptyArg) {
      return true;
    }
    const hasTools = Array.isArray(payload.tools) && payload.tools.length > 0;
    // Tool-start snapshot frames omit `done`; only result frames confirm completion.
    const toolsSettled =
      hasTools
      && payload.tools.every((t) => t && (t.done === true || t.is_error !== undefined));
    if (toolsSettled) {
      this.settledToolsByStep.set(stepNum, payload.tools);
    }
    const isNewest = stepNum >= this.lastNum;
    const wasHidden = this.box.classList.contains('hidden');
    const hasError =
      Array.isArray(payload.tools) &&
      payload.tools.some((t) => Boolean(t?.is_error));
    const apply = () => {
      this.settled = false;
      this.box.classList.remove('hidden');
      const info = this.ensureRow(stepNum);
      if (hasTools) {
        info.settled = toolsSettled;
      }
      info.baseLabel = this.labelFor(stepNum, payload);
      this.applyPendingTtft(stepNum, info, payload);
      if (
        (payload.status === 'running' || payload.status === 'retry') &&
        live &&
        info.ttftMs == null &&
        !info.waitingSince
      ) {
        info.waitingSince = nowMs();
      } else if (
        payload.channel === 'tool_call' &&
        (payload.name || payload.args_delta)
      ) {
        info.waitingSince = 0;
      }
      if (info.ttftMs == null && Number.isFinite(payload.ttft_ms)) {
        info.ttftMs = Math.max(0, Number(payload.ttft_ms));
        info.waitingSince = 0;
      }
      info.label = this.withTtft(info.baseLabel, info.ttftMs);
      if (isNewest) {
        this.lastLabel = info.label;
        this.toggle.textContent = stepSummary(
          this.byNum.size,
          this.syncPending ? '连接中断，待重连同步…' : info.label,
        );
        this.syncPhaseFromPayload(stepNum, payload, info);
      }
      if (hasError && this.isCollapsed() && !this.deferDom) {
        this.setListOpen(true);
      }
      this.renderIncremental(stepNum);
    };
    if (!this.deferDom && (wasHidden || (hasError && this.isCollapsed()))) {
      this.preserveAnchor(apply);
    } else {
      apply();
    }
    return true;
  }

  withTtft(base, ttftMs) {
    return ttftMs == null ? base : base + ' · ' + formatTtft(ttftMs);
  }

  waitingStep() {
    if (this.settled) {
      return 0;
    }
    const info = this.byNum.get(this.lastNum);
    if (info && info.waitingSince > 0 && info.ttftMs == null) {
      return this.lastNum;
    }
    return 0;
  }

  applyPendingTtft(stepNum, info, payload) {
    const pending = this.pendingTtft.get(stepNum);
    if (!pending || info.ttftMs != null) {
      return;
    }
    const rowAttempt = Math.max(
      Number(payload?.attempt) || 0,
      this.attemptByStep.get(stepNum) || 0,
    );
    this.pendingTtft.delete(stepNum);
    // A retry restarts the clock: a delta from an earlier attempt must never
    // pre-fill this row or hide its "waiting for first token" state.
    if (pending.attempt && rowAttempt && pending.attempt !== rowAttempt) {
      return;
    }
    info.ttftMs = pending.ms;
    info.waitingSince = 0;
    info.label = this.withTtft(info.baseLabel, pending.ms);
  }

  recordTtft(stepNum, ms, attempt = 0) {
    const num = Number(ms);
    if (!Number.isFinite(num) || num < 0) {
      return;
    }
    const info = this.byNum.get(stepNum);
    if (!info) {
      // A compacted snapshot delta can carry ttft_ms while the matching `step`
      // frame is outside the window: keep it for the same attempt until that
      // row is created (or read it through firstTtft).
      if (!this.pendingTtft.has(stepNum)) {
        this.pendingTtft.set(stepNum, {
          ms: num,
          attempt: Number(attempt) || this.attemptByStep.get(stepNum) || 0,
        });
      }
      return;
    }
    if (info.ttftMs == null) {
      info.ttftMs = num;
    }
    info.waitingSince = 0;
    info.label = this.withTtft(info.baseLabel || info.label, info.ttftMs);
    if (!this.syncPending && (stepNum === this.lastNum || !this.waitingStep())) {
      this.toggle.textContent = stepSummary(this.byNum.size, info.label);
    }
    this.renderIncremental(stepNum);
  }

  firstTtft() {
    for (const info of this.byNum.values()) {
      if (info.ttftMs != null) {
        return info.ttftMs;
      }
    }
    if (this.pendingTtft?.size) {
      const entries = [...this.pendingTtft.entries()].sort(
        (a, b) => a[0] - b[0],
      );
      for (const [stepNum, pending] of entries) {
        const cur = this.attemptByStep.get(stepNum) || 0;
        if (pending.attempt && cur && pending.attempt !== cur) {
          continue;
        }
        return pending.ms;
      }
    }
    return null;
  }

  renderWaiting(elapsedSec) {
    if (this.syncPending) {
      return;
    }
    const retry = this.activeAttempts > 1
      ? `（第 ${this.activeAttempts} 次重试）`
      : '';
    const label = '等待首字' + retry + ' '
      + Math.max(0, elapsedSec).toFixed(1) + 's…';
    const next = stepSummary(this.byNum.size, label);
    if (this.toggle.textContent !== next) {
      this.toggle.textContent = next;
    }
  }

  clearWaiting() {
    for (const info of this.byNum.values()) {
      info.waitingSince = 0;
    }
  }

  syncPhaseFromPayload(stepNum, payload, info) {
    const prevPhase = this.phase;
    let nextPhase = this.phase;
    let nextTool = this.activeTool;
    const hasTools = Array.isArray(payload.tools) && payload.tools.length > 0;
    if (hasTools && !info.settled) {
      nextPhase = 'tool';
      nextTool = payload.tools[payload.tools.length - 1].name || 'tool';
    } else if (payload.status === 'retry' || payload.status === 'running') {
      nextPhase = 'ttft';
      nextTool = '';
      this.activeAttempts = this.attemptByStep.get(stepNum) || 0;
    } else if (hasTools) {
      if (this.phase === 'tool') {
        nextPhase = 'running';
        nextTool = '';
      }
    } else if (payload.channel === 'tool_call' && !info.settled) {
      nextPhase = 'tool';
      const calls = this.toolByStep.get(stepNum);
      const cur = calls?.get(Number(payload.index) || 0)?.name || payload.name || '';
      nextTool = cur.split(' ')[0] || 'tool';
    }
    if (nextPhase !== prevPhase) {
      this.phaseSince = nowMs();
    }
    this.phase = nextPhase;
    this.activeTool = nextTool;
  }

  flush() {
    this.deferDom = false;
    if (!this.isCollapsed() && this.byNum.size) {
      this.render();
    }
  }

  seal() {
    this.awaitingResume = true;
  }

  settle(stateLabel) {
    this.clearWaiting();
    if (!this.byNum.size) {
      return;
    }
    const apply = () => {
      this.settled = true;
      const ttft = this.firstTtft();
      // Settled turns never create another row: drop pending latencies so they
      // cannot leak into a later resume of the same view.
      this.pendingTtft.clear();
      const label =
        ttft == null ? stateLabel : formatTtft(ttft) + ' · ' + stateLabel;
      this.toggle.textContent = stepSummary(this.byNum.size, label);
      if (!this.deferDom) {
        this.render();
      }
    };
    if (!this.deferDom && !this.isCollapsed()) {
      this.preserveAnchor(apply);
    } else {
      apply();
    }
  }
}
