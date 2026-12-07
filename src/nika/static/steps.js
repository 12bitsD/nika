import { escapeHtml } from './escape.js';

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

export class TurnSteps {
  constructor(doc) {
    this.doc = doc;
    this.byNum = new Map();
    this.toolByStep = new Map();
    this.settled = false;
    this.awaitingResume = false;
    this.deferDom = false;
    this.rowsRendered = false;
    this.lastNum = 0;
    this.prevLastNum = 0;
    this.lastLabel = '';
    this.box = doc.createElement('div');
    this.box.className = 'steps-box hidden';
    this.toggle = doc.createElement('button');
    this.toggle.type = 'button';
    this.toggle.className = 'steps-toggle';
    this.list = doc.createElement('div');
    this.list.className = 'steps-list hidden';
    this.toggle.onclick = () => {
      const hidden = this.list.classList.toggle('hidden');
      if (!hidden) {
        this.render();
      }
    };
    this.box.append(this.toggle, this.list);
  }

  isCollapsed() {
    return this.list.classList.contains('hidden');
  }

  rowHtml(info, isLast) {
    const mark = this.settled
      ? '<span class="ok">✓</span> '
      : '<span class="running">●</span> ';
    const prefix = isLast ? '└─ ' : '├─ ';
    return prefix + mark + escapeHtml(info.label);
  }

  writeRow(info, isLast) {
    const html = this.rowHtml(info, isLast);
    if (info.html !== html) {
      info.html = html;
      if (!info.row && !this.isCollapsed()) {
        info.row = this.doc.createElement('div');
        info.row.className = 'step-row';
        this.list.appendChild(info.row);
      }
      if (info.row) {
        info.row.innerHTML = html;
      }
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
    this.prevLastNum = this.lastNum;
    this.lastNum = stepNum;
    const info = { row: null, label: 'step ' + String(stepNum) + ' · running' };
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
    if (Array.isArray(payload.tools) && payload.tools.length) {
      return 'tool_call: ' + this.formatTools(payload.tools);
    }
    if (payload.channel === 'tool_call') {
      return 'tool_call: ' + this.toolNames(stepNum, payload);
    }
    if (payload.status === 'retry') {
      const attempt = String(payload.attempt || 2);
      return 'step ' + String(stepNum) + ' · 第 ' + attempt + ' 次重试';
    }
    const calls = this.toolByStep.get(stepNum);
    if (calls?.size) {
      return 'tool_call: ' + [...calls.values()]
        .map((c) => (c.summary ? c.name + ' ' + c.summary : c.name))
        .join(', ');
    }
    const status = payload.status || 'running';
    return 'step ' + String(stepNum) + ' · ' + status;
  }

  resetForResume() {
    this.awaitingResume = false;
    this.byNum.clear();
    this.toolByStep.clear();
    this.rowsRendered = false;
    this.lastNum = 0;
    this.prevLastNum = 0;
    this.list.innerHTML = '';
  }

  record(payload) {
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
    this.settled = false;
    this.box.classList.remove('hidden');
    const info = this.ensureRow(stepNum);
    info.label = this.labelFor(stepNum, payload);
    this.lastLabel = info.label;
    this.toggle.textContent = stepSummary(this.byNum.size, info.label);
    this.renderIncremental(stepNum);
    return true;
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
    if (!this.byNum.size) {
      return;
    }
    this.settled = true;
    this.toggle.textContent = stepSummary(this.byNum.size, stateLabel);
    if (!this.deferDom) {
      this.render();
    }
  }
}
