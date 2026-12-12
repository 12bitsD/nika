import { copyText } from './controls.js';
import { threadApiUrl } from './store.js';
import { MarkdownStreamView } from './stream_markdown.js';

function parseSseBlock(block) {
  let event = 'message';
  const dataLines = [];
  for (const line of block.split(/\r?\n/)) {
    if (!line || line.startsWith(':')) {
      continue;
    }
    if (line.startsWith('event:')) {
      event = line.slice(6).trim();
    } else if (line.startsWith('data:')) {
      dataLines.push(line.slice(5).trimStart());
    }
  }
  if (!dataLines.length) {
    return null;
  }
  try {
    return { event, data: JSON.parse(dataLines.join('\n')) };
  } catch {
    return null;
  }
}

export class BtwPanel {
  constructor(doc, hooks) {
    this.doc = doc;
    this.hooks = hooks;
    this.root = null;
    this.md = null;
    this.ctrl = null;
    this.answer = '';
    this.question = '';
    this.activeThread = '';
  }

  _ensureMounted() {
    if (this.root) {
      return;
    }
    const doc = this.doc;
    const root = doc.createElement('section');
    root.className = 'btw-panel';
    root.setAttribute('role', 'dialog');
    root.setAttribute('aria-label', '只读旁路快问');

    const head = doc.createElement('header');
    head.className = 'btw-panel-head';
    const title = doc.createElement('span');
    title.className = 'btw-panel-title';
    title.textContent = '⚡ 旁路快问 · 只读不打断主任务';

    const actions = doc.createElement('div');
    actions.className = 'btw-panel-actions';
    const copyBtn = doc.createElement('button');
    copyBtn.type = 'button';
    copyBtn.className = 'btw-btn btw-copy-btn';
    copyBtn.textContent = '复制';
    copyBtn.addEventListener('click', () => {
      void copyText(doc, this.answer, copyBtn);
    });

    const stopBtn = doc.createElement('button');
    stopBtn.type = 'button';
    stopBtn.className = 'btw-btn btw-stop-btn';
    stopBtn.textContent = '停止';
    stopBtn.addEventListener('click', () => this.stop());

    const closeBtn = doc.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'btw-btn btw-close-btn';
    closeBtn.setAttribute('aria-label', '关闭旁路卡片');
    closeBtn.textContent = '✕';
    closeBtn.addEventListener('click', () => this.close());

    actions.append(copyBtn, stopBtn, closeBtn);
    head.append(title, actions);

    const qEl = doc.createElement('div');
    qEl.className = 'btw-panel-question';
    const statusEl = doc.createElement('div');
    statusEl.className = 'btw-panel-status';
    const bodyEl = doc.createElement('div');
    bodyEl.className = 'btw-panel-body markdown-body';

    root.append(head, qEl, statusEl, bodyEl);
    doc.body.appendChild(root);

    this.root = root;
    this.questionEl = qEl;
    this.statusEl = statusEl;
    this.bodyEl = bodyEl;
    this.copyBtn = copyBtn;
    this.stopBtn = stopBtn;
    this.closeBtn = closeBtn;
    this.md = new MarkdownStreamView(doc, bodyEl);
  }

  _setStatus(text, isError = false) {
    if (!this.statusEl) {
      return;
    }
    this.statusEl.textContent = text;
    this.statusEl.classList.toggle('is-error', Boolean(isError));
  }

  async ask(rawQuestion, threadKey = '') {
    const question = String(rawQuestion || '').trim();
    if (!question) {
      return false;
    }
    const tk = threadKey || this.hooks.currentThread?.() || 'web:draft';
    this._ensureMounted();
    if (this.ctrl) {
      this.ctrl.abort();
      this.ctrl = null;
    }
    const ctrl = new AbortController();
    this.ctrl = ctrl;
    this.activeThread = tk;
    this.question = question;
    this.answer = '';
    this.questionEl.textContent = question;
    this.root.classList.remove('hidden');
    while (this.bodyEl.firstChild) {
      this.bodyEl.removeChild(this.bodyEl.firstChild);
    }
    this.md = new MarkdownStreamView(this.doc, this.bodyEl);
    this.stopBtn.disabled = false;
    this._setStatus('正在连接只读旁路…');

    let res;
    try {
      res = await this.hooks.api(threadApiUrl(tk, '/btw'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: question }),
        signal: ctrl.signal,
      });
    } catch (err) {
      const cancelled = ctrl.signal.aborted || this.ctrl !== ctrl;
      if (this.ctrl === ctrl) {
        this.ctrl = null;
        this.stopBtn.disabled = true;
        const aborted = err && err.name === 'AbortError';
        this._setStatus(aborted ? '已停止' : '网络错误，请重试', !aborted);
      }
      return cancelled ? 'cancelled' : false;
    }
    if (!res.ok || !res.body) {
      let reason = 'HTTP ' + String(res.status);
      try {
        const data = await res.json();
        if (data && data.error) {
          reason = String(data.error);
        }
      } catch {
        // keep HTTP status
      }
      if (res.status === 429) {
        reason = '旁路快问并发已满，请稍后再试';
      }
      const cancelled = ctrl.signal.aborted || this.ctrl !== ctrl;
      if (this.ctrl === ctrl) {
        this.ctrl = null;
        this.stopBtn.disabled = true;
        this._setStatus('发送失败: ' + reason, true);
      }
      return cancelled ? 'cancelled' : false;
    }
    this._setStatus('只读旁路流式回答中…');
    return this._consume(res.body, ctrl);
  }

  async _consume(body, ctrl) {
    const reader = body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    let failed = false;
    let completed = false;
    let cancelled = false;
    try {
      while (this.ctrl === ctrl && !ctrl.signal.aborted) {
        const { done, value } = await reader.read();
        if (done) {
          break;
        }
        buf += decoder.decode(value, { stream: true });
        let idx = buf.indexOf('\n\n');
        while (idx >= 0) {
          const rawBlock = buf.slice(0, idx).replace(/\r\n/g, '\n');
          buf = buf.slice(idx + 2);
          idx = buf.indexOf('\n\n');
          const msg = parseSseBlock(rawBlock);
          if (msg && this.ctrl === ctrl) {
            const state = this._applyEvent(msg.event, msg.data || {}, ctrl);
            if (state === 'cancelled') {
              cancelled = true;
            } else if (state === 'error') {
              failed = true;
            } else if (state === 'done') {
              completed = true;
            }
          }
        }
      }
    } catch (err) {
      const aborted =
        ctrl.signal.aborted ||
        this.ctrl !== ctrl ||
        (err && err.name === 'AbortError');
      if (aborted) {
        cancelled = true;
      } else {
        failed = true;
        if (this.ctrl === ctrl) {
          this._setStatus('连接已中断', true);
        }
      }
    } finally {
      if (ctrl.signal.aborted || this.ctrl !== ctrl) {
        cancelled = true;
      }
      try {
        reader.releaseLock();
      } catch {
        // reader already released
      }
      if (this.ctrl === ctrl) {
        this.ctrl = null;
        this.stopBtn.disabled = true;
        this.md?.finish(this.answer);
      }
    }
    if (cancelled) {
      return 'cancelled';
    }
    if (this.answer) {
      return true;
    }
    return !failed && completed;
  }

  _applyEvent(event, data, ctrl) {
    if (this.ctrl !== ctrl) {
      return 'cancelled';
    }
    if (event === 'text_delta') {
      this.answer += String(data.delta || '');
      this.md?.update(this.answer, true);
      return 'delta';
    }
    if (event === 'btw_done') {
      this.answer = String(data.content ?? this.answer);
      this.md?.finish(this.answer);
      this._setStatus('已完成 · 未写入主会话');
      this.stopBtn.disabled = true;
      return 'done';
    }
    if (event === 'btw_error') {
      const cancelled = Boolean(data.cancelled);
      this._setStatus(
        cancelled ? '已停止' : '错误: ' + String(data.error || '旁路快问失败'),
        !cancelled,
      );
      this.stopBtn.disabled = true;
      return cancelled ? 'cancelled' : 'error';
    }
    return 'other';
  }

  stop() {
    if (this.ctrl) {
      const ctrl = this.ctrl;
      this.ctrl = null;
      ctrl.abort();
      this.stopBtn.disabled = true;
      this._setStatus('已停止');
      this.md?.finish(this.answer);
    }
  }

  close() {
    this.stop();
    if (this.root) {
      this.root.classList.add('hidden');
    }
  }
}
