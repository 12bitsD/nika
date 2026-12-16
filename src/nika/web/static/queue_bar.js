import { isImeComposing } from './controls.js';
import { threadApiUrl } from './store.js';

const PREVIEW_CHARS = 80;
const REFRESH_DEBOUNCE_MS = 100;
const REFRESH_STATES = new Set([
  'queued', 'queue_updated', 'stopped', 'decided', 'resumed', 'switched',
]);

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

function previewOf(text) {
  const flat = String(text || '').trim().replace(/\s+/g, ' ');
  return flat.length > PREVIEW_CHARS
    ? flat.slice(0, PREVIEW_CHARS) + '…'
    : flat;
}

export class QueueBar {
  constructor(doc, hooks = {}) {
    this.doc = doc;
    this.hooks = hooks;
    this.root = doc.getElementById('queueBar') || makeEl(doc, 'div', 'queue-bar hidden');
    this.items = [];
    this.runningTaskId = '';
    this.specialistBusy = false;
    this.expanded = new Set();
    this.editing = new Set();
    this.drafts = new Map();
    this.editRows = new Map();
    this.reqSeq = 0;
    this.refreshTimer = null;
  }

  scope() {
    return {
      tk: this.hooks.currentThread?.() || '',
      spec: this.hooks.currentSpecialist?.() || 'main',
    };
  }

  setContext() {
    if (this.refreshTimer !== null) {
      clearTimeout(this.refreshTimer);
      this.refreshTimer = null;
    }
    this.expanded.clear();
    this.editing.clear();
    this.drafts.clear();
    this.editRows.clear();
    this.items = [];
    this.render();
    void this.refresh();
  }

  applyHistory() {
    void this.refresh();
  }

  scheduleRefresh() {
    if (this.refreshTimer !== null) {
      clearTimeout(this.refreshTimer);
    }
    this.refreshTimer = setTimeout(() => {
      this.refreshTimer = null;
      void this.refresh();
    }, REFRESH_DEBOUNCE_MS);
  }

  onEvent(ev) {
    if (ev?.kind === 'state_sync' && REFRESH_STATES.has(ev.payload?.state)) {
      this.scheduleRefresh();
      return;
    }
    if (ev?.kind === 'final' || ev?.kind === 'agent_report' || ev?.kind === 'error') {
      this.scheduleRefresh();
    }
  }

  async refresh() {
    const { tk, spec } = this.scope();
    if (!tk || typeof this.hooks.api !== 'function') {
      return;
    }
    const seq = ++this.reqSeq;
    try {
      const url = threadApiUrl(tk, '/queue?specialist=') + encodeURIComponent(spec);
      const r = await this.hooks.api(url);
      if (seq !== this.reqSeq || !r || !r.ok) {
        return;
      }
      const data = await r.json();
      if (seq !== this.reqSeq || !data?.ok) {
        return;
      }
      const cur = this.scope();
      if (cur.tk !== tk || cur.spec !== spec) {
        return;
      }
      this.items = Array.isArray(data.items) ? data.items : [];
      this.runningTaskId = String(data.running_task_id || '');
      this.specialistBusy = Boolean(data.specialist_busy);
      this.parallelElsewhere = Boolean(data.parallel_elsewhere);
      this.render();
    } catch {
      // Keep last known queue state on transient network errors.
    }
  }

  async control(action, item, text = '') {
    const { tk, spec } = this.scope();
    if (!tk) {
      return false;
    }
    try {
      const r = await this.hooks.api(threadApiUrl(tk, '/control'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action, target: item.task_id, text, specialist: spec }),
      });
      const data = r && typeof r.json === 'function' ? await r.json() : {};
      if (!r || !r.ok || data?.ok === false) {
        const msg = data?.error === 'turn_busy'
          ? '当前任务暂时无法接收插话，消息仍在队列中'
          : data?.error === 'awaiting_decision'
            ? '当前分身正在等待拍板，请先批准或拒绝后再操作'
            : '队列状态已变化（可能已开始执行）';
        this.hooks.notify?.(msg);
        await this.refresh();
        return false;
      }
      await this.refresh();
      return true;
    } catch {
      this.hooks.notify?.('队列操作失败：网络错误');
      return false;
    }
  }

  cancelEdit(id) {
    this.editing.delete(id);
    this.drafts.delete(id);
    this.editRows.delete(id);
    this.render();
  }

  queueStatusLabel(item) {
    const spec = this.scope().spec || 'main';
    return `${spec} · 排队 #${item.position} · ${this.hintText()}`;
  }

  syncRowActions(row, item) {
    if (!row._previewBtn) {
      return;
    }
    const prompt = String(item.prompt || '');
    const isOpen = this.expanded.has(item.task_id);
    const queueLabel = this.queueStatusLabel(item);
    row._previewBtn.textContent = `#${item.position} ${previewOf(prompt)}`;
    row._previewBtn.title = prompt;
    row._previewBtn.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
    row._previewBtn.setAttribute('aria-label', `${queueLabel}：${previewOf(prompt)}`);
    if (row._statusEl) {
      row._statusEl.textContent = queueLabel;
    }
    if (row._steerBtn) {
      row._steerBtn.disabled = !this.runningTaskId;
    }
  }

  renderItem(item) {
    const doc = this.doc;
    const id = String(item.task_id);
    const prompt = String(item.prompt || '');
    const isOpen = this.expanded.has(id);
    const isEditing = this.editing.has(id);
    const row = makeEl(doc, 'div', 'queue-item');
    row.dataset.taskId = id;

    const head = makeEl(doc, 'div', 'queue-item-head');
    const expandBtn = makeEl(
      doc,
      'button',
      'queue-preview-btn',
      `#${item.position} ${previewOf(prompt)}`,
    );
    const queueLabel = this.queueStatusLabel(item);
    expandBtn.type = 'button';
    expandBtn.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
    expandBtn.setAttribute('aria-label', `${queueLabel}：${previewOf(prompt)}`);
    expandBtn.title = prompt;
    expandBtn.onclick = () => {
      if (this.expanded.has(id)) {
        this.expanded.delete(id);
      } else {
        this.expanded.add(id);
      }
      this.render();
    };
    row._previewBtn = expandBtn;

    const actions = makeEl(doc, 'div', 'queue-item-actions');
    const editBtn = makeEl(doc, 'button', 'ghost-btn sm queue-edit-btn', isEditing ? '取消' : '编辑');
    editBtn.type = 'button';
    editBtn.onclick = () => {
      if (this.editing.has(id)) {
        this.cancelEdit(id);
      } else {
        const latest = this.items.find((it) => String(it.task_id) === id);
        this.editing.add(id);
        this.expanded.add(id);
        this.drafts.set(id, String(latest?.prompt ?? prompt));
        this.render();
      }
    };
    const delBtn = makeEl(doc, 'button', 'ghost-btn sm queue-del-btn', '删除');
    delBtn.type = 'button';
    delBtn.onclick = () => {
      void this.control('queue_delete', item);
    };
    const steerBtn = makeEl(doc, 'button', 'ghost-btn sm queue-steer-btn', '立即插话');
    steerBtn.type = 'button';
    steerBtn.disabled = !this.runningTaskId;
    steerBtn.title = this.runningTaskId
      ? '立即转为插话注入当前运行任务'
      : '当前没有正在运行的任务';
    steerBtn.onclick = () => {
      void this.control('queue_steer', item);
    };
    row._steerBtn = steerBtn;
    actions.append(editBtn, delBtn, steerBtn);
    head.append(expandBtn, actions);
    row.appendChild(head);

    if (isEditing) {
      const editWrap = makeEl(doc, 'div', 'queue-edit-wrap');
      const input = makeEl(doc, 'textarea', 'queue-edit-input');
      input.rows = 3;
      input.value = this.drafts.has(id) ? this.drafts.get(id) : prompt;
      input.oninput = () => this.drafts.set(id, input.value);
      input.onkeydown = (e) => {
        if (isImeComposing(e)) {
          return;
        }
        if (e.key === 'Escape') {
          e.preventDefault();
          e.stopPropagation?.();
          this.cancelEdit(id);
          return;
        }
        if (e.key === 'Enter' && (e.metaKey || e.ctrlKey) && !e.shiftKey) {
          e.preventDefault();
          e.stopPropagation?.();
          void this.saveEdit(item, input.value);
        }
      };
      const saveBtn = makeEl(doc, 'button', 'btn primary sm queue-save-btn', '保存');
      saveBtn.type = 'button';
      saveBtn.onclick = () => {
        void this.saveEdit(item, input.value);
      };
      editWrap.append(input, saveBtn);
      row.appendChild(editWrap);
      this.editRows.set(id, row);
    } else if (isOpen) {
      row.appendChild(makeEl(doc, 'div', 'queue-full-text', prompt));
    }
    const statusEl = makeEl(doc, 'div', 'queue-item-status muted', queueLabel);
    row._statusEl = statusEl;
    row.appendChild(statusEl);
    return row;
  }

  async saveEdit(item, text) {
    const cleaned = String(text || '').trim();
    if (!cleaned) {
      this.hooks.notify?.('消息内容不能为空');
      return;
    }
    if (await this.control('queue_edit', item, cleaned)) {
      const id = String(item.task_id);
      this.editing.delete(id);
      this.drafts.delete(id);
      this.editRows.delete(id);
      this.render();
    }
  }

  hintText() {
    if (this.runningTaskId || this.specialistBusy) {
      return '等本卡当前任务收尾后按序执行';
    }
    if (this.parallelElsewhere) {
      return '即将执行（其他卡并行运行中，不阻塞本卡）';
    }
    return '即将执行';
  }

  render() {
    const doc = this.doc;
    const items = this.items || [];
    this.root.classList.toggle('hidden', items.length === 0);
    const head = makeEl(doc, 'div', 'queue-bar-head');
    head.appendChild(makeEl(doc, 'span', 'queue-bar-title', `待发队列 (${items.length})`));
    head.appendChild(makeEl(doc, 'span', 'queue-bar-hint muted', this.hintText()));
    if (!items.length) {
      this.editRows.clear();
      this.root.replaceChildren(head);
      return;
    }
    const list = makeEl(doc, 'div', 'queue-list');
    const liveIds = new Set();
    const nextEditRows = new Map();
    for (const item of items) {
      const id = String(item.task_id);
      liveIds.add(id);
      const existingEdit = this.editRows.get(id);
      if (this.editing.has(id) && existingEdit) {
        // Keep the live <textarea> node untouched across SSE refreshes so
        // focus, cursor selection, and active IME composition survive.
        this.syncRowActions(existingEdit, item);
        nextEditRows.set(id, existingEdit);
        list.appendChild(existingEdit);
      } else {
        const built = this.renderItem(item);
        if (this.editing.has(id)) {
          nextEditRows.set(id, built);
        }
        list.appendChild(built);
      }
    }
    for (const oldId of this.editRows.keys()) {
      if (!liveIds.has(oldId)) {
        this.editing.delete(oldId);
        this.drafts.delete(oldId);
      }
    }
    this.editRows = nextEditRows;
    this.root.replaceChildren(head, list);
  }
}
