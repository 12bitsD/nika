import {
  canApplySlashOutcome,
  captureSubmitSnapshot,
  describeSendUi,
  planSlashOutcome,
  shouldClearDraft,
  shouldDedupSubmit,
} from './composer_state.js';
import { resolveTargetSendContext } from './controls.js';
import { ComposerDrafts } from './drafts.js';
import { icon, setIconText } from './icons.js';
import { MentionController } from './mentions.js';
import { SlashCommandRouter } from './slash_commands.js';
import {
  STORAGE_KEYS,
  readSendMode,
  readText,
  threadApiUrl,
  writeSendMode,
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
    this.modeToggle = doc.getElementById('sendModeToggle');
    this.sendMode = readSendMode();
    this.syncSendModeUi();
    this.pendingByThread = new Map();
    this.uploadingByThread = new Map();
    this.drafts = new ComposerDrafts();
    this.submitting = new Set();
    this.submitChains = new Map();
    this.queuedSnaps = new Map();
    this.chainEpochs = new Map();
    this.activeSnaps = new Map();
    this.tailSnaps = new Map();
    this.uploads = new Map();
    this.uploadErrors = new Map();
    this.failedRequestIds = new Map();
    this.slash = new SlashCommandRouter(this, this.hooks);
    this._mentionPrevSpec = null;
    this._mentionAgent = null;
    this._mentionSending = 0;
    this.mention = new MentionController(doc, this, this.hooks);
    this.workspace = readText(STORAGE_KEYS.workspace, '');
    this.followedWorkspace = '';
    this.updateWsUi();
  }

  setSendMode(mode, persist = true) {
    this.sendMode = persist ? writeSendMode(mode) : (mode === 'queue' ? 'queue' : 'steer');
    this.syncSendModeUi();
    return this.sendMode;
  }

  toggleSendMode() {
    return this.setSendMode(this.sendMode === 'queue' ? 'steer' : 'queue');
  }

  oppositeSendMode() {
    return this.sendMode === 'queue' ? 'steer' : 'queue';
  }

  syncSendModeUi() {
    const target = resolveTargetSendContext(this.doc, {}, this.specialist);
    const ui = describeSendUi({
      sendMode: this.sendMode,
      isRunning: target.isRunning,
      targetSpecialist: target.targetSpecialist,
      targetStatus: target.targetStatus,
    });
    const btn = this.modeToggle;
    if (btn) {
      if (btn.textContent !== ui.modeLabel) btn.textContent = ui.modeLabel;
      if (btn.dataset && btn.dataset.mode !== ui.sendMode) btn.dataset.mode = ui.sendMode;
      if (btn.getAttribute('aria-pressed') !== ui.modeAriaPressed) {
        btn.setAttribute('aria-pressed', ui.modeAriaPressed);
      }
      btn.classList.toggle('is-queue', ui.isQueue);
      if (btn.title !== ui.modeTitle) btn.title = ui.modeTitle;
    }
    const sendBtn = this.doc.getElementById('sendBtn');
    if (sendBtn) {
      if (sendBtn.title !== ui.sendTitle) sendBtn.title = ui.sendTitle;
      if (sendBtn.getAttribute('aria-label') !== ui.sendAriaLabel) {
        sendBtn.setAttribute('aria-label', ui.sendAriaLabel);
      }
    }
    const hint = this.doc.getElementById('sendStatusHint');
    if (hint) {
      if (hint.textContent !== ui.statusHint) hint.textContent = ui.statusHint;
      hint.classList.toggle('hidden', !ui.statusHint);
    }
  }

  get specialist() {
    return this.specSel.value || 'main';
  }

  setSpecialist(spec) {
    const role = spec || 'main';
    this.specSel.value = role;
    this.mSpecSel.value = role;
    this.syncSendModeUi();
  }

  setWorkspace(repo, { notify = true } = {}) {
    const next = repo || '';
    const changed = next !== this.workspace;
    this.workspace = next;
    writeText(STORAGE_KEYS.workspace, this.workspace);
    this.updateWsUi();
    this.mention?.onWorkspaceChange();
    if (changed && notify) {
      this.hooks.onWorkspaceChange?.(this.workspace);
    }
  }

  setFollowedWorkspace(name) {
    const next = String(name || '');
    if (next === this.followedWorkspace) {
      return;
    }
    this.followedWorkspace = next;
    this.updateWsUi();
  }

  updateWsUi() {
    const followed = !this.workspace && Boolean(this.followedWorkspace);
    const base = this.workspace || this.followedWorkspace || '本地';
    const label = followed ? base + ' (自动)' : base;
    setIconText(this.wsBtn, 'folder', label);
    this.wsBtn.title = followed
      ? '自动跟随工作区: ' + base + ' (/ws 绑定)'
      : '目标代码仓: ' + label + ' (/ws)';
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
    const val = this.wsInput.value.trim();
    this.wsInput.classList.add('hidden');
    if (this.hooks.openPalette) {
      this.hooks.openPalette('workspace', { query: val });
      return;
    }
    if (this.hooks.tryBindWorkspace) {
      void Promise.resolve(this.hooks.tryBindWorkspace(val)).catch(() => {});
    }
  }

  cancelWorkspace() {
    this.wsInput.value = this.workspace;
    this.wsInput.classList.add('hidden');
  }

  focus() {
    this.input.focus();
  }

  setInputValue(value) {
    this.input.value = value;
    this.updateChrome();
  }

  clear() {
    this.setInputValue('');
  }

  insertTextAtCursor(snippet) {
    const el = this.input;
    if (!el) {
      return;
    }
    const cur = String(el.value || '');
    const start = typeof el.selectionStart === 'number' ? el.selectionStart : cur.length;
    const end = typeof el.selectionEnd === 'number' ? el.selectionEnd : cur.length;
    const before = cur.slice(0, start);
    const after = cur.slice(end);
    const padBefore = before && !before.endsWith('\n') && !before.endsWith(' ') ? ' ' : '';
    const padAfter = after && !after.startsWith('\n') && !after.startsWith(' ') ? ' ' : '';
    const text = padBefore + snippet + padAfter;
    if (typeof el.setRangeText === 'function') {
      el.setRangeText(text, start, end, 'end');
    } else {
      el.value = before + text + after;
      const caret = start + text.length;
      el.selectionStart = caret;
      el.selectionEnd = caret;
    }
    this.updateChrome();
    this.focus();
  }

  updateChrome() {
    const input = this.input;
    input.style.height = 'auto';
    const scrollH = input.scrollHeight;
    input.style.overflowY = scrollH > MAX_TEXTAREA_HEIGHT ? 'auto' : 'hidden';
    const height = Math.min(scrollH, MAX_TEXTAREA_HEIGHT);
    input.style.height = String(height) + 'px';
    const hideCursor =
      this.doc.activeElement === input || input.value.length > 0;
    this.cursor.classList.toggle('hidden', hideCursor);
    input.parentNode?.classList.toggle('is-idle-empty', !hideCursor);
    const mentionOwns = Boolean(this.mention?.syncTrigger());
    if (!mentionOwns) {
      this.hooks.onSlashInput(input.value);
    }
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

  pendingUploadCount(threadKey) {
    return (this.uploadingByThread.get(threadKey) || []).length;
  }

  renderAtts(threadKey) {
    const atts = this.attachmentsFor(threadKey);
    const uploading = this.uploadingByThread.get(threadKey) || [];
    this.attBar.innerHTML = '';
    for (const name of uploading) {
      const chip = this.doc.createElement('span');
      chip.className = 'att-chip uploading';
      chip.textContent = '上传中 · ' + name;
      this.attBar.appendChild(chip);
    }
    for (const att of atts) {
      const chip = this.doc.createElement('span');
      chip.className = 'att-chip';
      const label = this.doc.createElement('span');
      label.textContent = att.filename;
      const rm = this.doc.createElement('button');
      rm.type = 'button';
      rm.innerHTML = icon('close');
      rm.title = '移除附件';
      rm.setAttribute('aria-label', '移除附件 ' + att.filename);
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

  trackUploading(threadKey, names) {
    this.uploadingByThread.set(threadKey, names);
    if (this.hooks.currentThread() === threadKey) {
      this.renderAtts(threadKey);
    }
  }

  async uploadFile(file, threadKey) {
    const fd = new FormData();
    fd.append('file', file);
    fd.append('session_key', threadKey);
    const report = (msg) => {
      this.uploadErrors ??= new Map();
      const errs = this.uploadErrors.get(threadKey) || [];
      errs.push({ name: file?.name || '附件', message: msg });
      this.uploadErrors.set(threadKey, errs);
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
        if (r.status === 413) {
          report('附件超过大小上限（最大 32MB），请压缩后再试');
        } else {
          report('附件上传失败(' + String(r.status) + ')，请稍后重试');
        }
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
    const batch = [...(files || [])];
    if (!batch.length) {
      return;
    }
    const prev = this.uploads.get(threadKey) || Promise.resolve();
    const names = [
      ...(this.uploadingByThread.get(threadKey) || []),
      ...batch.map((f) => f.name || '附件'),
    ];
    this.trackUploading(threadKey, names);
    const batchNames = batch.map((f) => f.name || '附件');
    const task = prev.then(() => {
      return Promise.all(batch.map((f) => this.uploadFile(f, threadKey)));
    });
    this.uploads.set(threadKey, task);
    try {
      await task;
    } finally {
      const remaining = (this.uploadingByThread.get(threadKey) || []).filter(
        (n) => !batchNames.includes(n),
      );
      if (remaining.length) {
        this.trackUploading(threadKey, remaining);
      } else {
        this.uploadingByThread.delete(threadKey);
      }
      if (this.uploads.get(threadKey) === task) {
        this.uploads.delete(threadKey);
      }
      if (this.hooks.currentThread() === threadKey) {
        this.renderAtts(threadKey);
      }
    }
  }

  newClientRequestId() {
    const c = globalThis.crypto;
    if (c && typeof c.randomUUID === 'function') return c.randomUUID();
    let hex = '';
    if (c && typeof c.getRandomValues === 'function') {
      const bytes = c.getRandomValues(new Uint8Array(16));
      hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
    } else {
      hex = `${Date.now().toString(16)}${Math.random().toString(16).slice(2)}${Math.random().toString(16).slice(2)}`;
    }
    hex = hex.replace(/[^0-9a-f]/gi, '').padEnd(32, '0').slice(0, 32);
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-4${hex.slice(13, 16)}-a${hex.slice(17, 20)}-${hex.slice(20, 32)}`;
  }

  messageBody(text, atts, sendMode = '', route = null, clientRequestId = '') {
    const mode = sendMode === 'queue' || sendMode === 'steer'
      ? sendMode
      : this.sendMode;
    return {
      text,
      client_request_id: clientRequestId || this.newClientRequestId(),
      specialist: route ? route.specialist : this.specialist,
      workspace: route ? (route.workspace || null) : (this.workspace || null),
      attachment_ids: atts.map((a) => a.attachment_id),
      send_mode: mode,
    };
  }

  async postMessage(threadKey, body) {
    const timeout = globalThis.AbortSignal?.timeout?.(30000);
    const r = await this.hooks.api(threadApiUrl(threadKey, '/messages'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      ...(timeout ? { signal: timeout } : {}),
    });
    const data =
      typeof r.json === 'function' ? await r.json().catch(() => null) : null;
    const accepted = r.ok && Boolean(data) && data.ok !== false;
    return { accepted, status: r.status, data };
  }

  clearDraftIfUnchanged(text, isCurrent) {
    if (isCurrent() && this.input.value.trim() === text) {
      this.clear();
    }
  }

  activateThread(threadKey) {
    const next = this.drafts.switchTo(threadKey, this.input.value);
    this.mention?.resetForThread();
    this.setInputValue(next);
    this.renderAtts(threadKey);
  }

  failDraft({ threadKey, text, message }) {
    const isActive = this.hooks.currentThread() === threadKey;
    const next = this.drafts.recordFailure({
      threadKey, text, isActive, currentValue: this.input.value,
    });
    if (next !== null && next !== this.input.value) {
      this.setInputValue(next);
    }
    if (isActive) {
      this.hooks.notify(message);
    }
  }

  trySlashCommand(raw) {
    return Boolean(this.slash.execute(raw));
  }

  handleRejectedSend(res, threadKey, text, isCurrent) {
    const staleAtt =
      res.status === 404 && res.data?.error === 'attachment_not_found';
    if (staleAtt) {
      this.setAttachments(threadKey, []);
      if (isCurrent()) {
        this.renderAtts(threadKey);
      }
      this.failDraft({
        threadKey,
        text,
        message: '附件已过期被清理，请重新添加后再发；文字草稿已保留',
      });
      return;
    }
    const reason =
      res.status === 409
        ? '任务阻塞中，请先停止当前任务'
        : String(res.status);
    const msg = '发送失败: ' + reason + '；草稿和附件已保留';
    this.failDraft({ threadKey, text, message: msg });
  }

  submit(threadKey, isCurrent, sendModeOverride = '') {
    this.mention?.hide();
    this.submitChains ??= new Map();
    this.queuedSnaps ??= new Map();
    this.chainEpochs ??= new Map();
    this.activeSnaps ??= new Map();
    this.tailSnaps ??= new Map();
    const mode = sendModeOverride === 'queue' || sendModeOverride === 'steer'
      ? sendModeOverride
      : this.sendMode;
    let snap = captureSubmitSnapshot({
      threadKey,
      rawInput: this.input.value,
      specialist: this.specialist,
      workspace: this.workspace,
      sendMode: mode,
      mentionAgent: this._mentionAgent,
      mentionPrevSpec: this._mentionPrevSpec,
      isCurrent,
    });
    const busy = this.submitting.has(threadKey);
    if (busy) {
      if (
        shouldDedupSubmit(
          this.activeSnaps.get(threadKey),
          this.tailSnaps.get(threadKey),
          snap,
          this.input.value,
        )
      ) {
        return undefined;
      }
      const atts = this.attachmentsFor(threadKey);
      const uploading = (this.uploadingByThread?.get(threadKey) || []).length;
      if (!snap.text && !atts.length && !uploading) {
        return undefined;
      }
      snap = captureSubmitSnapshot({
        threadKey,
        rawInput: this.input.value,
        specialist: this.specialist,
        workspace: this.workspace,
        sendMode: mode,
        mentionAgent: this._mentionAgent,
        mentionPrevSpec: this._mentionPrevSpec,
        fromQueue: true,
        needsUpload:
          uploading > 0 ||
          Boolean(this.uploads?.get(threadKey)) ||
          Boolean(this.uploadErrors?.get(threadKey)?.length),
        isCurrent,
      });
      if (shouldClearDraft(this.input.value, snap.text, isCurrent)) {
        this.clear();
      }
    } else {
      this.submitting.add(threadKey);
      this.activeSnaps.set(threadKey, snap);
    }
    const epoch = this.chainEpochs.get(threadKey) || 0;
    const queue = this.queuedSnaps.get(threadKey) || [];
    queue.push(snap);
    this.queuedSnaps.set(threadKey, queue);
    const prev = this.submitChains.get(threadKey) || Promise.resolve();
    const job = prev.catch(() => {}).then(() => {
      const q = this.queuedSnaps.get(threadKey) || [];
      const idx = q.indexOf(snap);
      if (idx >= 0) {
        q.splice(idx, 1);
      }
      if ((this.chainEpochs.get(threadKey) || 0) !== epoch) {
        return undefined;
      }
      return this._doSubmit(snap);
    });
    const tracked = job.finally(() => {
      if (this.submitChains.get(threadKey) === tracked) {
        this.submitChains.delete(threadKey);
        this.queuedSnaps.delete(threadKey);
        this.activeSnaps.delete(threadKey);
        this.tailSnaps.delete(threadKey);
        this.submitting.delete(threadKey);
      }
    });
    this.tailSnaps.set(threadKey, snap);
    this.submitChains.set(threadKey, tracked);
    return tracked;
  }

  async _doSubmit(snap) {
    const { threadKey, text, isCurrent } = snap;
    this.submitting.add(threadKey);
    this.activeSnaps.set(threadKey, snap);
    let inflightReq = null;
    try {
      if (text.startsWith('/')) {
        const isBtw = /^\/btw(?:\s|$)/i.test(text);
        if (!isBtw && this.hooks.slashSkillsReady) {
          await this.hooks.slashSkillsReady();
          const m = /^\/([a-z0-9][a-z0-9_-]*)(?:\s|$)/i.exec(text);
          if (m && this.hooks.slashSkillsEnsure) {
            await this.hooks.slashSkillsEnsure(m[1]);
          }
        }
        const canApply = canApplySlashOutcome(snap, this.input.value, isCurrent);
        const slash = this.slash.execute(text, { canPrefill: canApply });
        const action = planSlashOutcome(slash, canApply);
        if (slash) {
          if (action === 'async') {
            let result = false;
            try {
              result = await slash;
            } catch {
              result = false;
            }
            if (result === 'cancelled' || result) {
              if (canApply && !snap.fromQueue) {
                this.clearDraftIfUnchanged(text, isCurrent);
              }
            } else {
              this.failDraft({
                threadKey,
                text,
                message: '旁路快问发送失败；草稿已保留',
              });
            }
          } else if (action === 'clear' && !snap.fromQueue) {
            this.clearDraftIfUnchanged(text, isCurrent);
          }
          return;
        }
      }
      if (!snap.fromQueue || snap.needsUpload) {
        await this.uploads.get(threadKey);
      }
      const uploadErrs = !snap.fromQueue || snap.needsUpload
        ? (this.uploadErrors?.get(threadKey) || [])
        : [];
      if (!snap.fromQueue || snap.needsUpload) {
        this.uploadErrors?.delete(threadKey);
      }
      if (uploadErrs.length) {
        const names = uploadErrs.map((e) => e.name).join(', ');
        const followers = this.queuedSnaps.get(threadKey) || [];
        const combined = [text, ...followers.map((f) => f.text)]
          .filter(Boolean)
          .join('\n');
        this.failDraft({
          threadKey,
          text: combined,
          message: '附件上传失败（' + names + '），已阻止发送，请重新添加后再发',
        });
        this.mention?.restoreFailedRouting(snap.mentionAgent, snap.mentionPrevSpec);
        this.queuedSnaps.delete(threadKey);
        this.chainEpochs.set(threadKey, (this.chainEpochs.get(threadKey) || 0) + 1);
        this.submitChains.delete(threadKey);
        this.activeSnaps.delete(threadKey);
        this.tailSnaps.delete(threadKey);
        this.submitting.delete(threadKey);
        return;
      }
      const atts = this.attachmentsFor(threadKey);
      if (!text && !atts.length) {
        return;
      }
      const attKey = atts.map((a) => a.attachment_id).join(',');
      const failedReq = this.failedRequestIds?.get(threadKey);
      const routeKey = `${snap.specialist || ''}|${snap.workspace || ''}`;
      const clientRequestId =
        failedReq
        && failedReq.text === text
        && failedReq.attKey === attKey
        && failedReq.routeKey === routeKey
          ? failedReq.requestId
          : this.newClientRequestId();
      inflightReq = { text, attKey, routeKey, requestId: clientRequestId };
      const body = this.messageBody(text, atts, snap.sendMode, {
        specialist: snap.specialist,
        workspace: snap.workspace,
      }, clientRequestId);
      this._mentionSending += 1;
      let res;
      try {
        this.clearDraftIfUnchanged(text, isCurrent);
        if (snap.mentionAgent && !this.mention?.hasAgentToken()) {
          this._mentionPrevSpec = null;
          this._mentionAgent = null;
        }
        res = await this.postMessage(threadKey, body);
      } finally {
        this._mentionSending -= 1;
      }
      if (!res.accepted) {
        this.failedRequestIds?.delete(threadKey);
        this.handleRejectedSend(res, threadKey, text, isCurrent);
        this.mention?.restoreFailedRouting(snap.mentionAgent, snap.mentionPrevSpec);
        return;
      }
      this.afterSend({
        threadKey, isCurrent, text, atts, data: res.data, sendMode: snap.sendMode,
      });
      this.hooks.onSettled(threadKey);
    } catch (err) {
      if (inflightReq) {
        (this.failedRequestIds ??= new Map()).set(threadKey, inflightReq);
      }
      const msg = '发送失败: 网络错误；草稿和附件已保留';
      this.failDraft({ threadKey, text, message: msg });
      this.mention?.restoreFailedRouting(snap.mentionAgent, snap.mentionPrevSpec);
    } finally {
      if (!this.submitChains.has(threadKey)) {
        this.submitting.delete(threadKey);
      }
    }
  }

  afterSend({ threadKey, isCurrent, text, atts, data, sendMode = '' }) {
    this.failedRequestIds?.delete(threadKey);
    const sentIds = new Set(atts.map((a) => a.attachment_id));
    const rest = this.attachmentsFor(threadKey).filter((a) => {
      return !sentIds.has(a.attachment_id);
    });
    this.setAttachments(threadKey, rest);
    if (!isCurrent()) {
      return;
    }
    const fallback = text || atts.map((a) => a.filename).join(', ');
    const label = data.text || fallback;
    this.hooks.onSent(label, Boolean(data.steered), data.task_id, {
      queued: Boolean(data.queued),
      sendMode,
      attachments: atts.map((a) => ({
        attachment_id: a.attachment_id,
        filename: a.filename,
        mime_type: a.mime_type,
        width: a.width,
        height: a.height,
        url: a.url || '/api/attachments/' + a.attachment_id,
      })),
    });
    this.renderAtts(threadKey);
  }
}
