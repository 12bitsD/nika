import { postControl, setModeChip } from './controls.js';
import { IDS } from './store.js';

export class ThreadActions {
  constructor(doc, deps) {
    this.doc = doc;
    this.deps = deps;
    this.deciding = false;
  }

  async runControl(body, label) {
    const tk = this.deps.currentThread();
    const gen = this.deps.session.generation;
    const isCurrent = () => {
      const sameThread = this.deps.currentThread() === tk;
      return sameThread && this.deps.session.generation === gen;
    };
    try {
      const r = await postControl(tk, body, this.deps.api);
      const d = await r.json().catch(() => ({}));
      if (!r.ok || !d.ok) {
        if (isCurrent()) {
          this.deps.notify(label + '失败: ' + String(r.status) + '；请重试');
        }
        return null;
      }
      return { isCurrent, data: d };
    } catch (err) {
      if (isCurrent()) {
        this.deps.notify(label + '失败: 网络错误；请重试');
      }
      return null;
    }
  }

  async archiveCurrent() {
    this.deps.closePalette();
    const archived = Boolean(this.deps.isCurrentArchived?.());
    const action = archived ? 'unarchive' : 'archive';
    const label = archived ? '取消归档' : '归档';
    const res = await this.runControl({ action }, label);
    if (res?.isCurrent()) {
      await this.deps.refreshThreads();
    }
  }

  async setMode(mode, goal = '') {
    this.deps.closePalette();
    const res = await this.runControl(
      { action: 'set_mode', target: mode },
      '切换模式',
    );
    if (!res?.isCurrent()) {
      return false;
    }
    const next = res.data?.execution_mode || mode;
    setModeChip(this.doc, next);
    const row = this.deps.model.byKey.get(this.deps.currentThread());
    if (row) {
      row.execution_mode = next;
    }
    this.deps.refreshThreads();
    if (goal) {
      await this.deps.sendGoal?.(goal);
    }
    return true;
  }

  setDecisionBusy(busy) {
    for (const id of ['approveBtn', 'rejectBtn']) {
      const btn = this.doc.getElementById(id);
      if (btn) {
        btn.disabled = busy;
      }
    }
    this.doc.querySelectorAll?.('[data-plan-decision]')?.forEach((btn) => {
      btn.disabled = busy;
    });
  }

  async decide(decision) {
    if (this.deciding) {
      return;
    }
    this.deciding = true;
    this.setDecisionBusy(true);
    try {
      const { feed } = this.deps;
      const seq = feed.approvalSeq;
      const oldTaskId = feed.taskIdForApproval(feed.approvalId);
      const noteEl = this.doc.getElementById('decisionNote');
      const note = noteEl && noteEl.value ? noteEl.value.trim() : '';
      const text = note || (decision === 'revise' ? '请修改计划' : '');
      const body = {
        action: 'decide',
        decision,
        approval_id: feed.approvalId,
        ...(text ? { text } : {}),
      };
      const res = await this.runControl(body, '拍板');
      if (!res?.isCurrent()) {
        return;
      }
      if (res.data?.execution_mode) {
        setModeChip(this.doc, res.data.execution_mode);
        const row = this.deps.model.byKey.get(this.deps.currentThread());
        if (row) {
          row.execution_mode = res.data.execution_mode;
        }
      }
      if (decision !== 'reject' && res.data?.task_id) {
        feed.adoptResumedTask(oldTaskId, res.data.task_id);
      }
      if (feed.approvalSeq === seq) {
        feed.clearApproval(oldTaskId);
      }
    } finally {
      this.deciding = false;
      this.setDecisionBusy(false);
    }
  }

  async doLogout() {
    this.deps.closePalette();
    try {
      await fetch('/auth/logout', { method: 'POST' });
    } finally {
      this.deps.showLogin();
    }
  }

  toggleArchived() {
    const showArchived = this.deps.model.toggleArchived();
    for (const id of [IDS.archToggleBtn, IDS.mArchToggleBtn]) {
      const btn = this.doc.getElementById(id);
      btn.classList.toggle('active', showArchived);
      btn.textContent = showArchived ? '隐藏归档' : '显示归档';
    }
    this.deps.refreshThreads();
  }
}
