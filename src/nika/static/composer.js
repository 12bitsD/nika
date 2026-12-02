import { SlashCommandRouter } from './slash_commands.js';
import {
  STORAGE_KEYS,
  readText,
  threadApiUrl,
  writeText,
} from './store.js';

const MAX_TEXTAREA_HEIGHT = 180;

export class ComposerController {
  constructor(doc, hooks) {
    this.doc = doc;
    this.hooks = hooks;
    this.input = doc.getElementById('msgInput');
    this.cursor = doc.getElementById('blockCursor');
    this.attBar = doc.getElementById('attBar');
    this.specSel = doc.getElementById('specSel');
    this.mSpecSel = doc.getElementById('mSpecSel');
    this.wsBtn = doc.getElementById('wsBtn');
    this.wsInput = doc.getElementById('wsInput');
    this.mWsInput = doc.getElementById('mWsInput');
    this.fileInput = doc.getElementById('fileInput');
    this.pendingByThread = new Map();
    this.failedDrafts = new Map();
    this.submitting = new Set();
    this.uploads = new Map();
    this.slash = new SlashCommandRouter(this, this.hooks);
    this.workspace = readText(STORAGE_KEYS.workspace, '');
    this.updateWsUi();
  }

  get specialist() {
    return this.specSel.value || 'main';
  }

  setSpecialist(spec) {
    this.specSel.value = spec || '';
    this.mSpecSel.value = spec || '';
  }

  setWorkspace(repo) {
    this.workspace = repo || '';
    writeText(STORAGE_KEYS.workspace, this.workspace);
    this.updateWsUi();
  }

  updateWsUi() {
    this.wsBtn.textContent = 'ws:' + (this.workspace || 'local');
    this.wsInput.value = this.workspace;
    if (this.doc.activeElement !== this.mWsInput) {
      this.mWsInput.value = this.workspace;
    }
  }

  focusWorkspace(isMobile) {
    this.hooks.closePalette();
    if (isMobile) {
      this.hooks.setMobilePage('guide');
      this.mWsInput.focus();
      return;
    }
    this.wsInput.classList.remove('hidden');
    this.wsInput.focus();
    this.wsInput.select();
  }

  commitWorkspace() {
    this.setWorkspace(this.wsInput.value.trim());
    this.wsInput.classList.add('hidden');
  }

  focus() {
    this.input.focus();
  }

  clear() {
    this.input.value = '';
    this.updateChrome();
  }

  updateChrome() {
    const input = this.input;
    input.style.height = 'auto';
    const height = Math.min(input.scrollHeight, MAX_TEXTAREA_HEIGHT);
    input.style.height = String(height) + 'px';
    const hideCursor =
      this.doc.activeElement === input || input.value.length > 0;
    this.cursor.classList.toggle('hidden', hideCursor);
    this.hooks.onSlashInput(input.value);
  }

  applyStarter(starter) {
    this.hooks.closePalette();
    if (this.hooks.hasTurns()) {
      this.hooks.newSession();
    }
    this.setSpecialist(starter.tag || 'main');
    this.setWorkspace(starter.ws || '');
    this.hooks.setMobilePage('chat');
    this.input.value = starter.prompt;
    this.updateChrome();
    this.focus();
    const end = this.input.value.length;
    this.input.setSelectionRange(end, end);
  }

  attachmentsFor(threadKey) {
    return this.pendingByThread.get(threadKey) || [];
  }

  setAttachments(threadKey, list) {
    if (list.length) {
      this.pendingByThread.set(threadKey, list);
    } else {
      this.pendingByThread.delete(threadKey);
    }
  }

  renderAtts(threadKey) {
    const atts = this.attachmentsFor(threadKey);
    this.attBar.innerHTML = '';
    for (const att of atts) {
      const chip = this.doc.createElement('span');
      chip.className = 'att-chip';
      const label = this.doc.createElement('span');
      label.textContent = '[file: ' + att.filename + ']';
      const rm = this.doc.createElement('button');
      rm.type = 'button';
      rm.textContent = '×';
      rm.title = '移除附件';
      rm.onclick = () => {
        const rest = this.attachmentsFor(threadKey).filter((x) => {
          return x.attachment_id !== att.attachment_id;
        });
        this.setAttachments(threadKey, rest);
        this.renderAtts(threadKey);
      };
      chip.append(label, rm);
      this.attBar.appendChild(chip);
    }
  }

  async uploadFile(file, threadKey) {
    const fd = new FormData();
    fd.append('file', file);
    fd.append('session_key', threadKey);
    const report = (msg) => {
      if (this.hooks.currentThread() === threadKey) {
        this.hooks.notify(msg);
      }
    };
    try {
      const r = await this.hooks.api('/api/attachments', {
        method: 'POST',
        body: fd,
      });
      if (!r.ok) {
        report('附件上传失败: ' + String(r.status));
        return;
      }
      const data = await r.json();
      if (!data || !data.attachment_id) {
        report('附件上传失败: 响应无效');
        return;
      }
      const list = [...this.attachmentsFor(threadKey), data];
      this.pendingByThread.set(threadKey, list);
      if (this.hooks.currentThread() === threadKey) {
        this.renderAtts(threadKey);
      }
    } catch (err) {
      report('附件上传失败: 网络错误');
    }
  }

  async uploadFiles(files, threadKey) {
    const prev = this.uploads.get(threadKey) || Promise.resolve();
    const task = prev.then(async () => {
      for (const file of files || []) {
        await this.uploadFile(file, threadKey);
      }
    });
    this.uploads.set(threadKey, task);
    try {
      await task;
    } finally {
      if (this.uploads.get(threadKey) === task) {
        this.uploads.delete(threadKey);
      }
    }
  }

  messageBody(text, atts) {
    return {
      text,
      specialist: this.specSel.value || null,
      workspace: this.workspace || null,
      attachment_ids: atts.map((a) => a.attachment_id),
    };
  }

  async postMessage(threadKey, body) {
    const r = await this.hooks.api(threadApiUrl(threadKey, '/messages'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = r.ok ? await r.json() : null;
    const accepted = r.ok && Boolean(data) && data.ok !== false;
    return { accepted, status: r.status, data };
  }

  clearDraftIfUnchanged(text, isCurrent) {
    if (isCurrent() && this.input.value.trim() === text) {
      this.input.value = '';
      this.updateChrome();
    }
  }

  activateThread(threadKey) {
    this.renderAtts(threadKey);
    this.restoreFailedDraft(threadKey);
  }

  restoreFailedDraft(threadKey, { mergeCurrent = false } = {}) {
    const failed = this.failedDrafts.get(threadKey);
    if (!failed) {
      return;
    }
    this.failedDrafts.delete(threadKey);
    const current = this.input.value;
    if (!mergeCurrent || !current.trim()) {
      this.input.value = failed;
    } else if (current.trim() !== failed) {
      this.input.value = failed + '\n' + current;
    } else {
      return;
    }
    this.updateChrome();
  }

  failDraft({ threadKey, text, message }) {
    if (text) {
      this.failedDrafts.set(threadKey, text);
    }
    if (this.hooks.currentThread() === threadKey) {
      this.restoreFailedDraft(threadKey, { mergeCurrent: true });
    }
    this.hooks.notify(message);
  }

  async submit(threadKey, isCurrent) {
    if (this.submitting.has(threadKey)) {
      return;
    }
    const text = this.input.value.trim();
    if (text.startsWith('/')) {
      const slash = this.slash.execute(text);
      if (slash) {
        if (slash === 'handled') {
          this.clear();
        }
        return;
      }
    }
    this.submitting.add(threadKey);
    try {
      await this.uploads.get(threadKey);
      const atts = this.attachmentsFor(threadKey);
      if (!text && !atts.length) {
        return;
      }
      this.clearDraftIfUnchanged(text, isCurrent);
      const res = await this.postMessage(
        threadKey,
        this.messageBody(text, atts),
      );
      if (!res.accepted) {
        const reason =
          res.status === 409
            ? '任务阻塞中，请先停止当前任务'
            : String(res.status);
        const msg = '发送失败: ' + reason + '；草稿和附件已保留';
        this.failDraft({ threadKey, text, message: msg });
        return;
      }
      this.afterSend({ threadKey, isCurrent, text, atts, data: res.data });
      this.hooks.onSettled();
    } catch (err) {
      const msg = '发送失败: 网络错误；草稿和附件已保留';
      this.failDraft({ threadKey, text, message: msg });
    } finally {
      this.submitting.delete(threadKey);
    }
  }

  afterSend({ threadKey, isCurrent, text, atts, data }) {
    const sentIds = new Set(atts.map((a) => a.attachment_id));
    const rest = this.attachmentsFor(threadKey).filter((a) => {
      return !sentIds.has(a.attachment_id);
    });
    this.setAttachments(threadKey, rest);
    if (!isCurrent()) {
      return;
    }
    const fallback = text || atts.map((a) => a.filename).join(', ');
    const label = data.steered && data.text ? data.text : fallback;
    this.hooks.onSent(label, Boolean(data.steered), data.task_id);
    this.renderAtts(threadKey);
  }
}
