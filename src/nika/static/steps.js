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
    this.box = doc.createElement('div');
    this.box.className = 'steps-box hidden';
    this.toggle = doc.createElement('button');
    this.toggle.type = 'button';
    this.toggle.className = 'steps-toggle';
    this.list = doc.createElement('div');
    this.list.className = 'steps-list hidden';
    this.toggle.onclick = () => {
      this.list.classList.toggle('hidden');
    };
    this.box.append(this.toggle, this.list);
  }

  render() {
    const nums = [...this.byNum.keys()];
    const mark = this.settled
      ? '<span class="ok">✓</span> '
      : '<span class="running">●</span> ';
    nums.forEach((num, i) => {
      const info = this.byNum.get(num);
      const prefix = i === nums.length - 1 ? '└─ ' : '├─ ';
      const html = prefix + mark + escapeHtml(info.label);
      if (info.html !== html) {
        info.html = html;
        info.row.innerHTML = html;
      }
    });
  }

  ensureRow(stepNum) {
    const existing = this.byNum.get(stepNum);
    if (existing) {
      return existing;
    }
    const row = this.doc.createElement('div');
    row.className = 'step-row';
    this.list.appendChild(row);
    const info = { row, label: 'step ' + String(stepNum) + ' · running' };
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
    const name = mergeToolName(calls.get(idx), payload.name) || '…';
    calls.set(idx, name);
    return [...calls.values()].join(', ');
  }

  labelFor(stepNum, payload) {
    if (payload.channel === 'tool_call') {
      return 'tool_call: ' + this.toolNames(stepNum, payload);
    }
    const calls = this.toolByStep.get(stepNum);
    if (calls?.size) {
      return 'tool_call: ' + [...calls.values()].join(', ');
    }
    const status = payload.status || 'running';
    return 'step ' + String(stepNum) + ' · ' + status;
  }

  resetForResume() {
    this.awaitingResume = false;
    this.byNum.clear();
    this.toolByStep.clear();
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
    this.render();
    this.toggle.textContent = stepSummary(this.byNum.size, info.label);
    return true;
  }

  seal() {
    this.awaitingResume = true;
  }

  settle(stateLabel) {
    if (!this.byNum.size) {
      return;
    }
    this.settled = true;
    this.render();
    this.toggle.textContent = stepSummary(this.byNum.size, stateLabel);
  }
}
