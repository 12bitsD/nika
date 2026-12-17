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
    this.wsMenu = doc.getElementById('wsMenu');
    this.wsInput = doc.getElementById('wsInput');
    this.mWsInput = doc.getElementById('mWsInput');
    this.mWsSelect = doc.getElementById('mWsSelect');
    this.deviceSel = doc.getElementById('deviceSel');
    this.mDeviceSel = doc.getElementById('mDeviceSel');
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
    this.device = readText(STORAGE_KEYS.device, 'local') || 'local';
    this.workspaces = [];
    this.devices = [{ name: 'local', label: '本机', online: true }];
    this._selectGen = 0;
    this._editGen = -1;
    this._threadHasRow = false;
    this._catalogLoaded = false;
    this._catalogPromise = null;
    this.followedWorkspace = '';
    this.updateWsUi();
    this.updateDeviceUi();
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

  _setSelectOptions(sel, items, currentValue) {
    if (!sel) return;
    const list = items.some((it) => it.value === currentValue)
      ? items
      : [...items, {
        value: currentValue,
        label: currentValue || '默认 / 未设置',
        disabled: false,
      }];
    if (
      typeof sel.replaceChildren === 'function'
      && typeof this.doc.createElement === 'function'
    ) {
      const nodes = list.map((it) => {
        const opt = this.doc.createElement('option');
        opt.value = it.value;
        opt.textContent = it.label;
        opt.disabled = Boolean(it.disabled);
        return opt;
      });
      sel.replaceChildren(...nodes);
      if (
        typeof globalThis.HTMLOptionsCollection === 'undefined'
        || !(sel.options instanceof globalThis.HTMLOptionsCollection)
      ) {
        sel.options = nodes;
      }
    } else {
      sel.options = list.map((it) => ({
        value: it.value, label: it.label, disabled: Boolean(it.disabled),
      }));
    }
    sel.value = currentValue;
  }

  _renderWsMenu() {
    if (
      !this.wsMenu
      || typeof this.wsMenu.replaceChildren !== 'function'
      || typeof this.doc.createElement !== 'function'
    ) {
      return;
    }
    const mkItem = (value, name, meta, dirty, isCustom = false) => {
      const btn = this.doc.createElement('button');
      btn.type = 'button';
      btn.className = 'ws-menu-item'
        + (!isCustom && value === this.workspace ? ' is-active' : '');
      btn.setAttribute('role', 'menuitem');
      if (isCustom) {
        btn.dataset.wsCustom = '1';
      } else {
        btn.dataset.wsValue = value;
      }
      const nameSpan = this.doc.createElement('span');
      nameSpan.className = 'ws-menu-name';
      nameSpan.textContent = name;
      btn.appendChild(nameSpan);
      if (meta || dirty) {
        const metaSpan = this.doc.createElement('span');
        metaSpan.className = 'ws-menu-meta';
        metaSpan.textContent = meta || '';
        if (dirty) {
          const dot = this.doc.createElement('span');
          dot.className = 'ws-menu-dirty';
          dot.textContent = '●';
          dot.title = '有未提交改动';
          metaSpan.appendChild(dot);
        }
        btn.appendChild(metaSpan);
      }
      return btn;
    };
    const nodes = [mkItem('', '默认 / 未设置', '', false)];
    for (const w of this.workspaces) {
      const val = w.display_name || w.path || w.name;
      const branch = w.is_repo ? (w.branch || 'git') : '';
      nodes.push(mkItem(val, w.name || val, branch, Boolean(w.dirty)));
    }
    nodes.push(mkItem('', '自定义…', '', false, true));
    this.wsMenu.replaceChildren(...nodes);
  }

  setWorkspace(repo, { notify = true } = {}) {
    const next = String(repo || '').trim();
    const changed = next !== this.workspace;
    this._editGen = this._selectGen;
    this.workspace = next;
    writeText(STORAGE_KEYS.workspace, this.workspace);
    this.updateWsUi();
    this.mention?.onWorkspaceChange();
    if (changed && notify) {
      this.hooks.onWorkspaceChange?.(this.workspace);
      void this._persistSelection('workspace', next);
    }
  }

  setDevice(dev) {
    const next = String(dev || 'local').trim() || 'local';
    const changed = next !== this.device;
    this._editGen = this._selectGen;
    this.device = next;
    writeText(STORAGE_KEYS.device, next);
    this.updateDeviceUi();
    if (changed) {
      void this._persistSelection('device', next);
    }
  }

  async _persistSelection(kind, value) {
    if (!this._threadHasRow || !this.hooks.api) return;
    const tk = this.hooks.currentThread();
    const gen = this._selectGen;
    const path = kind === 'device' ? '/device' : '/workspace';
    const payload = kind === 'workspace'
      ? { workspace: value || '' }
      : { device: value || 'local' };
    try {
      const r = await this.hooks.api(threadApiUrl(tk, path), {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (gen !== this._selectGen || this.hooks.currentThread() !== tk) return;
      const data = typeof r.json === 'function'
        ? await r.json().catch(() => null)
        : null;
      if (gen !== this._selectGen || this.hooks.currentThread() !== tk) return;
      if (r.status === 404) {
        this._threadHasRow = false;
        return;
      }
      if (!r.ok) {
        const code = data?.error || String(r.status);
        const msg = code === 'device_offline'
          ? '设备 ' + value + ' 当前离线，未切换'
          : code === 'invalid_workspace' || code === 'invalid_device'
            ? '无效的' + (kind === 'device' ? '设备名' : '工作区路径')
            : '保存' + (kind === 'device' ? '设备' : '工作区') + '失败: ' + code;
        this.hooks.notify?.(msg);
        const row = this.hooks.threadRow?.(tk);
        if (row) this._applyRemoteSelection(row.workspace || '', row.device || 'local');
        return;
      }
      const row = this.hooks.threadRow?.(tk);
      if (row) row[kind] = kind === 'workspace' ? (value || null) : value;
      if (kind === 'workspace') this.hooks.onWorkspaceChange?.(this.workspace);
    } catch {
      if (gen === this._selectGen) this.hooks.notify?.('保存失败: 网络错误');
    }
  }

  _applyRemoteSelection(workspace, device) {
    this.workspace = String(workspace || '').trim();
    this.device = String(device || 'local').trim() || 'local';
    writeText(STORAGE_KEYS.workspace, this.workspace);
    writeText(STORAGE_KEYS.device, this.device);
    this.updateWsUi();
    this.updateDeviceUi();
  }

  _applyDraftSelection() {
    this.workspace = readText(STORAGE_KEYS.workspace, '');
    let dev = readText(STORAGE_KEYS.device, 'local') || 'local';
    const entry = this.devices.find((d) => d.name === dev);
    if (this._catalogLoaded && entry && !entry.online) {
      dev = 'local';
      writeText(STORAGE_KEYS.device, 'local');
    }
    this.device = dev;
    this.updateWsUi();
    this.updateDeviceUi();
  }

  syncThreadMeta(threadKey, meta) {
    if (!meta || threadKey !== this.hooks.currentThread()) return;
    const exists = Boolean(meta.thread_key || meta.thread_exists);
    if (this._editGen === this._selectGen) {
      if (exists) this._threadHasRow = true;
      return;
    }
    if (exists) {
      this._threadHasRow = true;
      this._applyRemoteSelection(meta.workspace || '', meta.device || 'local');
    } else if (meta.thread_exists === false) {
      this._threadHasRow = false;
    }
  }

  async refreshCatalogs(gen = this._selectGen, force = false) {
    if (!this.hooks.api) return;
    if (this._catalogPromise && !force && this._catalogGen === gen) {
      return this._catalogPromise;
    }
    this._catalogGen = gen;
    this._catalogPromise = (async () => {
      try {
        const [wsResp, devResp] = await Promise.all([
          this.hooks.api('/api/workspaces').catch(() => null),
          this.hooks.api('/api/devices').catch(() => null),
        ]);
        if (gen !== this._selectGen) return;
        if (wsResp?.ok && typeof wsResp.json === 'function') {
          const d = await wsResp.json().catch(() => null);
          if (gen !== this._selectGen) return;
          if (Array.isArray(d?.workspaces)) this.workspaces = d.workspaces;
        }
        if (devResp?.ok && typeof devResp.json === 'function') {
          const d = await devResp.json().catch(() => null);
          if (gen !== this._selectGen) return;
          if (Array.isArray(d?.devices) && d.devices.length) {
            this.devices = d.devices;
          }
        }
        this._catalogLoaded = true;
        this._catalogLoadedAt = Date.now();
        if (!this._threadHasRow && gen === this._selectGen) {
          const cur = this.devices.find((d) => d.name === this.device);
          if (cur && !cur.online) {
            this.device = 'local';
            writeText(STORAGE_KEYS.device, 'local');
          }
        }
        this.updateWsUi();
        this.updateDeviceUi();
      } finally {
        if (this._catalogGen === gen) this._catalogPromise = null;
      }
    })();
    return this._catalogPromise;
  }

  async ensureCatalogs(force = false) {
    const fresh = Date.now() - (this._catalogLoadedAt || 0) < 3000;
    if (!force && this._catalogLoaded && fresh) return;
    return this.refreshCatalogs(this._selectGen, force);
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
    const entry = this.workspaces.find(
      (w) => (w.display_name || w.path) === this.workspace || w.path === this.workspace,
    );
    const followed = !this.workspace && Boolean(this.followedWorkspace);
    const shortName = this.workspace
      ? (entry?.name || this.workspace.split('/').filter(Boolean).pop() || this.workspace)
      : (followed ? this.followedWorkspace + ' (自动)' : '默认');
    const label = shortName + (entry?.dirty ? ' ●' : '');
    if (this.wsBtn) {
      setIconText(this.wsBtn, 'folder', label);
      const branch = entry?.branch ? ' (' + entry.branch + ')' : '';
      this.wsBtn.title = followed
        ? '自动跟随工作区: ' + this.followedWorkspace + ' (/ws 绑定)'
        : '目标代码仓: ' + (this.workspace || '默认') + branch + ' (/ws)';
    }
    if (this.wsInput && this.doc.activeElement !== this.wsInput) {
      this.wsInput.value = this.workspace;
    }
    if (this.mWsInput && this.doc.activeElement !== this.mWsInput) {
      this.mWsInput.value = this.workspace;
    }
    this._renderWsMenu();
    if (this.mWsSelect) {
      const opts = [{ value: '', label: '默认 / 未设置', disabled: false }];
      for (const w of this.workspaces) {
        const val = w.display_name || w.path || w.name;
        const tag = w.branch ? ' (' + w.branch + (w.dirty ? ' ●' : '') + ')' : '';
        opts.push({ value: val, label: (w.name || val) + tag, disabled: false });
      }
      if (this.workspace && !opts.some((o) => o.value === this.workspace)) {
        opts.push({ value: this.workspace, label: this.workspace, disabled: false });
      }
      opts.push({ value: '__custom__', label: '自定义…', disabled: false });
      this._setSelectOptions(this.mWsSelect, opts, this.workspace || '');
    }
    this._syncSplitHint();
  }

  updateDeviceUi() {
    const opts = this.devices.map((d) => ({
      value: d.name,
      label: d.name === 'local'
        ? (d.label || '本机')
        : (d.online ? d.name : '⚠ ' + d.name + ' (离线)'),
      disabled: !d.online,
    }));
    const cur = this.devices.find((d) => d.name === this.device);
    const offline = this.device !== 'local' && Boolean(cur && !cur.online);
    for (const sel of [this.deviceSel, this.mDeviceSel]) {
      if (!sel) continue;
      this._setSelectOptions(sel, opts, this.device);
      sel.classList.toggle('is-offline', offline);
      sel.title = offline
        ? '当前绑定设备 ' + this.device + ' 已离线，请切回本机或在线节点'
        : 'bash 默认执行设备（文件工具仍操作本机工作区）';
    }
    this._syncSplitHint();
  }

  _syncSplitHint() {
    const hint = this.doc.getElementById('deviceSplitHint');
    if (!hint) return;
    const remote = Boolean(this.device && this.device !== 'local');
    const show = remote && Boolean(this.workspace);
    hint.classList.toggle('hidden', !show);
    hint.textContent = show
      ? 'bash 在远端 ' + this.device + ' 执行 · 文件工具仍在本地工作区'
      : '';
  }

  toggleWsMenu(force) {
    if (!this.wsMenu) {
      this.focusCustomWorkspace(false);
      return;
    }
    const show = typeof force === 'boolean'
      ? force
      : this.wsMenu.classList.contains('hidden');
    this.wsMenu.classList.toggle('hidden', !show);
    this.wsBtn?.setAttribute('aria-expanded', show ? 'true' : 'false');
    if (show) {
      this.hooks.closePalette();
      this.wsInput?.classList.add('hidden');
      void this.ensureCatalogs(false);
    }
  }

  closeWsMenu() {
    this.wsMenu?.classList.add('hidden');
    this.wsBtn?.setAttribute('aria-expanded', 'false');
  }

  focusWorkspace(isMobile) {
    this.hooks.closePalette();
    if (isMobile) {
      this.hooks.setMobilePage('guide');
      void this.ensureCatalogs(false);
      (this.mWsSelect || this.mWsInput)?.focus();
      return;
    }
    if (this.wsMenu) {
      this.toggleWsMenu(true);
      return;
    }
    this.focusCustomWorkspace(false);
  }

  focusCustomWorkspace(isMobile) {
    this.closeWsMenu();
    this.hooks.closePalette();
    if (isMobile) {
      this.hooks.setMobilePage('guide');
      this.mWsInput?.focus();
      return;
    }
    this.wsInput.classList.remove('hidden');
    this.wsInput.focus();
    this.wsInput.select();
  }

  commitWorkspace() {
    const val = this.wsInput.value.trim();
    this.wsInput.classList.add('hidden');
    if (this.hooks.tryBindWorkspace) {
      void Promise.resolve(this.hooks.tryBindWorkspace(val)).catch(() => {});
      return;
    }
    if (this.hooks.openPalette) {
      this.hooks.openPalette('workspace', { query: val });
      return;
    }
    this.setWorkspace(val);
  }

  cancelWorkspace() {
    this.wsInput.value = this.workspace;
    this.wsInput.classList.add('hidden');
    this.closeWsMenu();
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

  _liveSelection(threadKey, snap) {
    if (this.hooks.currentThread?.() === threadKey) {
      return { workspace: this.workspace, device: this.device };
    }
    const row = this.hooks.threadRow?.(threadKey);
    if (row) {
      return {
        workspace: row.workspace || '',
        device: row.device || 'local',
      };
    }
    return { workspace: snap.workspace, device: snap.device };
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
      device: route ? (route.device || 'local') : (this.device || 'local'),
      attachment_ids: atts.map((a) => a.attachment_id),
      send_mode: mode,
    };
  }

  async postMessage(threadKey, body) {
    const timeout = globalThis.AbortSignal?.timeout?.(30000);
    // Register the request id before the POST: a steer echo can race ahead of
    // the response and must still be recognised as this page's own send.
    const reqId = String(body?.client_request_id || '').trim();
    if (reqId) {
      this.hooks.onSendStart?.({ threadKey, clientRequestId: reqId });
    }
    let r;
    try {
      r = await this.hooks.api(threadApiUrl(threadKey, '/messages'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
        ...(timeout ? { signal: timeout } : {}),
      });
    } catch (err) {
      if (reqId) {
        this.hooks.onSendFailed?.({ threadKey, clientRequestId: reqId });
      }
      throw err;
    }
    const data =
      typeof r.json === 'function' ? await r.json().catch(() => null) : null;
    const accepted = r.ok && Boolean(data) && data.ok !== false;
    if (reqId && !accepted) {
      this.hooks.onSendFailed?.({ threadKey, clientRequestId: reqId });
    }
    return { accepted, status: r.status, data };
  }

  clearDraftIfUnchanged(text, isCurrent) {
    if (isCurrent() && this.input.value.trim() === text) {
      this.clear();
    }
  }

  activateThread(threadKey) {
    this._selectGen += 1;
    const gen = this._selectGen;
    this.closeWsMenu();
    this.wsInput?.classList.add('hidden');
    const next = this.drafts.switchTo(threadKey, this.input.value);
    this.mention?.resetForThread();
    this.setInputValue(next);
    this.renderAtts(threadKey);
    const row = this.hooks.threadRow?.(threadKey) || null;
    if (row) {
      this._threadHasRow = true;
      this._applyRemoteSelection(row.workspace || '', row.device || 'local');
    } else {
      this._threadHasRow = false;
      this._applyDraftSelection();
    }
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
    const devErr = res.data?.error;
    const reason =
      res.status === 409 && (devErr === 'device_offline' || devErr === 'device_unavailable' || devErr === 'unknown_device')
        ? '目标设备 ' + (res.data?.device || '') + ' 不可用或离线，请切回本机'
        : res.status === 400 && devErr === 'invalid_device'
          ? '无效的设备名'
          : res.status === 409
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
      device: this.device,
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
        device: this.device,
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
      const sel = snap.fromQueue
        ? this._liveSelection(threadKey, snap)
        : { workspace: snap.workspace, device: snap.device };
      const attKey = atts.map((a) => a.attachment_id).join(',');
      const failedReq = this.failedRequestIds?.get(threadKey);
      const routeKey = `${snap.specialist || ''}|${sel.workspace || ''}|${sel.device || 'local'}`;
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
        workspace: sel.workspace,
        device: sel.device,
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
        threadKey, isCurrent, text, atts, data: res.data,
        sendMode: snap.sendMode, clientRequestId,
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

  afterSend({
    threadKey, isCurrent, text, atts, data, sendMode = '',
    clientRequestId = '',
  }) {
    this.failedRequestIds?.delete(threadKey);
    const sentIds = new Set(atts.map((a) => a.attachment_id));
    const rest = this.attachmentsFor(threadKey).filter((a) => {
      return !sentIds.has(a.attachment_id);
    });
    this.setAttachments(threadKey, rest);
    const fallback = text || atts.map((a) => a.filename).join(', ');
    const label = data.text || fallback;
    if (data.duplicate === true) {
      // A retried send (same client_request_id) the server already ingested:
      // the message is in the log and was steered/queued by the first attempt,
      // so never append a second user line or open a turn for it.
      // The duplicate reply itself always reports steered=false, so the intent
      // comes from the request's send mode; the retried request id must leave
      // the pending set, otherwise its echo would later write a -1 shadow that
      // no POST response will ever consume.
      const mode = sendMode || (data.steered ? 'steer' : '');
      if (clientRequestId) {
        this.hooks.onSendSettled?.({ threadKey, clientRequestId });
      }
      this.renderAtts(threadKey);
      if (isCurrent()) {
        // `steer` only steered something if a turn was actually running: a
        // duplicate of an idle-thread send created a new turn instead.
        const steered = mode === 'steer'
          && Boolean(this.hooks.hasRunningTurn?.());
        this.hooks.onDuplicate?.({
          threadKey,
          text: label,
          taskId: data.task_id || '',
          steered,
          queued: mode === 'queue',
        });
      }
      return;
    }
    if (data.rewind === true) {
      // /rewind reply is a server receipt, not a user message: always
      // invalidate this thread's cache (even if the user switched away), and
      // let the hook schedule reload + deferred receipt for the active thread.
      this.renderAtts(threadKey);
      this.hooks.onRewind?.({
        threadKey,
        text: data.text || label,
        active: Boolean(isCurrent()),
      });
      return;
    }
    if (!isCurrent()) {
      return;
    }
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
