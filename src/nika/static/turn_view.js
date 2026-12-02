import { escapeHtml } from './escape.js';
import { MarkdownStreamView } from './stream_markdown.js';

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

export class TurnView {
  constructor(doc, taskId, specialist) {
    this.doc = doc;
    this.key = taskId;
    this.spec = specialist || 'main';
    this._rawText = '';
    this._segments = [];
    this.createdAt = '';
    this.steerBalance = new Map();
    this.body = null;
    this.md = null;
    this.head = null;
    this.stepsByNum = new Map();
    this.toolByStep = new Map();
    this.stepsSettled = false;
    this.awaitingResume = false;
    this.firstSeq = Number.POSITIVE_INFINITY;
    this.placed = false;
    this.promptRendered = false;
    this.terminal = false;
    this.finalized = false;

    this.root = doc.createElement('section');
    this.root.className = 'turn';
    this.root.dataset.taskId = taskId;
    this.stepsBox = doc.createElement('div');
    this.stepsBox.className = 'steps-box hidden';
    this.stepsToggle = doc.createElement('button');
    this.stepsToggle.type = 'button';
    this.stepsToggle.className = 'steps-toggle';
    this.stepsList = doc.createElement('div');
    this.stepsList.className = 'steps-list hidden';
    this.stepsToggle.onclick = () => {
      this.stepsList.classList.toggle('hidden');
    };
    this.stepsBox.append(this.stepsToggle, this.stepsList);
    this.slot = doc.createElement('div');
    this.slot.className = 'turn-slot';
    this.root.append(this.stepsBox, this.slot);
  }

  setSpecialist(specialist) {
    if (!specialist || specialist === 'main' || this.spec === specialist) {
      return;
    }
    this.spec = specialist;
    const badge = this.head?.querySelector('.badge');
    if (badge) {
      badge.textContent = '[' + specialist + ']';
    }
  }

  setCreatedAt(ts) {
    if (!this.createdAt && ts) {
      this.createdAt = ts;
    }
  }

  ensureBody() {
    if (this.body) {
      return this.body;
    }
    this.head = this.doc.createElement('div');
    this.head.className = 'agent-head';
    const badge = this.doc.createElement('span');
    badge.className = 'badge';
    badge.textContent = '[' + this.spec + ']';
    const time = this.doc.createElement('span');
    const parsed = this.createdAt ? new Date(this.createdAt) : null;
    const valid = parsed && !Number.isNaN(parsed.getTime());
    const when = valid ? parsed : new Date();
    time.textContent = when.toLocaleTimeString('zh-CN', {
      hour12: false,
    });
    this.head.append(badge, time);
    this.body = this.doc.createElement('div');
    this.body.className = 'agent-body';
    this.md = new MarkdownStreamView(this.doc, this.body);
    this.slot.insertBefore(this.head, this.slot.children[0] ?? null);
    this.slot.insertBefore(this.body, this.slot.children[1] ?? null);
    return this.body;
  }

  composeText() {
    const prior = this._segments.join('\n\n---\n\n');
    if (!prior) {
      return this._rawText;
    }
    return this._rawText ? `${prior}\n\n---\n\n${this._rawText}` : prior;
  }

  renderBody({ streaming = false } = {}) {
    this.ensureBody();
    const text = this.composeText();
    if (streaming) {
      this.md.update(text, true);
    } else {
      this.md.finish(text);
    }
  }

  ingestDelta(delta) {
    if (this.finalized) {
      return 'ignore';
    }
    this._rawText += String(delta || '');
    if (this.terminal) {
      this.finalizeStreaming();
      return 'final';
    }
    return 'stream';
  }

  settle({
    text = '', label = 'done', terminal = false, finalized = false,
  } = {}) {
    this.terminal = this.terminal || terminal;
    this.finalized = this.finalized || finalized;
    if (label === 'waiting') {
      this.sealSegment(text);
    } else if (text) {
      this.setBodyText(text);
    } else {
      this.finalizeStreaming();
    }
    this.settleSteps(label);
  }

  sealSegment(text) {
    const segment = text || this._rawText;
    if (segment) {
      this._segments.push(segment);
    }
    this._rawText = '';
    this.awaitingResume = true;
    this.finalizeStreaming();
  }

  appendError(text) {
    const box = this.doc.createElement('div');
    box.className = 'err-box';
    box.textContent = '✗ ' + text;
    this.slot.appendChild(box);
  }

  flushStreaming() {
    this.renderBody({ streaming: true });
  }

  finalizeStreaming() {
    if (!this.composeText() && !this.body) {
      return;
    }
    this.renderBody();
  }

  setBodyText(text) {
    this._rawText = text;
    this.renderBody();
  }

  claimSteerLine(text, isEcho) {
    const count = this.steerBalance.get(text) || 0;
    const matched = isEcho ? count > 0 : count < 0;
    const next = count + (isEcho ? -1 : 1);
    if (next === 0) {
      this.steerBalance.delete(text);
    } else {
      this.steerBalance.set(text, next);
    }
    return !matched;
  }

  addUserLine(text, { isSteer = false, isEcho = false } = {}) {
    if (!isSteer) {
      if (this.promptRendered) {
        return false;
      }
      this.promptRendered = true;
    } else if (!this.claimSteerLine(text, isEcho)) {
      return false;
    }
    const el = this.doc.createElement('div');
    el.className = 'user-line';
    const sign = this.doc.createElement('span');
    sign.className = 'prompt-sign';
    sign.textContent = '❯';
    const content = this.doc.createElement('span');
    content.textContent = text;
    el.append(sign, content);
    this.root.insertBefore(el, this.stepsBox);
    return true;
  }

  renderSteps() {
    const nums = [...this.stepsByNum.keys()];
    const mark = this.stepsSettled
      ? '<span class="ok">✓</span> '
      : '<span class="running">●</span> ';
    nums.forEach((num, i) => {
      const info = this.stepsByNum.get(num);
      const prefix = i === nums.length - 1 ? '└─ ' : '├─ ';
      const html = prefix + mark + escapeHtml(info.label);
      if (info.html !== html) {
        info.html = html;
        info.row.innerHTML = html;
      }
    });
  }

  ensureStepRow(stepNum) {
    const existing = this.stepsByNum.get(stepNum);
    if (existing) {
      return existing;
    }
    const row = this.doc.createElement('div');
    row.className = 'step-row';
    this.stepsList.appendChild(row);
    const info = { row, label: 'step ' + String(stepNum) + ' · running' };
    this.stepsByNum.set(stepNum, info);
    return info;
  }

  stepLabel(stepNum, payload) {
    if (payload.channel === 'tool_call') {
      const prev = this.toolByStep.get(stepNum) || '';
      const name = mergeToolName(prev, payload.name) || '…';
      this.toolByStep.set(stepNum, name);
      return 'tool_call: ' + name;
    }
    const tool = this.toolByStep.get(stepNum);
    if (tool) {
      return 'tool_call: ' + tool;
    }
    const status = payload.status || 'running';
    return 'step ' + String(stepNum) + ' · ' + status;
  }

  resetStepsForResume() {
    this.awaitingResume = false;
    this.stepsByNum.clear();
    this.toolByStep.clear();
    this.stepsList.innerHTML = '';
  }

  recordStep(payload) {
    if (this.terminal) {
      return false;
    }
    if (this.awaitingResume) {
      this.resetStepsForResume();
    }
    const stepNum = Number(payload.step) || this.stepsByNum.size + 1;
    const isEmptyArg =
      payload.channel === 'tool_call' &&
      !payload.name &&
      this.toolByStep.has(stepNum);
    if (isEmptyArg) {
      return true;
    }
    this.stepsSettled = false;
    this.stepsBox.classList.remove('hidden');
    const info = this.ensureStepRow(stepNum);
    info.label = this.stepLabel(stepNum, payload);
    this.renderSteps();
    const summary = stepSummary(this.stepsByNum.size, info.label);
    this.stepsToggle.textContent = summary;
    return true;
  }

  settleSteps(stateLabel) {
    if (!this.stepsByNum.size) {
      return;
    }
    this.stepsSettled = true;
    this.renderSteps();
    const summary = stepSummary(this.stepsByNum.size, stateLabel);
    this.stepsToggle.textContent = summary;
  }

  attach(payload) {
    const wrap = this.doc.createElement('div');
    wrap.className = 'att-out';
    if ((payload.mime_type || '').startsWith('image/')) {
      const img = this.doc.createElement('img');
      img.src = payload.url;
      img.alt = payload.filename || 'attachment';
      wrap.appendChild(img);
    } else {
      const a = this.doc.createElement('a');
      a.href = payload.url;
      a.target = '_blank';
      a.rel = 'noopener';
      a.textContent = '[file: ' + (payload.filename || 'attachment') + ']';
      wrap.appendChild(a);
    }
    this.slot.appendChild(wrap);
  }
}
