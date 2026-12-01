import { postControl } from './controls.js';
import { IDS } from './store.js';

export class ThreadActions {
  constructor(doc, deps) {
    this.doc = doc;
    this.deps = deps;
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
      return isCurrent;
    } catch (err) {
      if (isCurrent()) {
        this.deps.notify(label + '失败: 网络错误；请重试');
      }
      return null;
    }
  }

  async archiveCurrent() {
    this.deps.closePalette();
    const isCurrent = await this.runControl({ action: 'archive' }, '归档');
    if (!isCurrent) {
      return;
    }
    await this.deps.refreshThreads();
    if (isCurrent()) {
      this.deps.notify('sys: archived · web');
    }
  }

  async decide(decision) {
    const { feed } = this.deps;
    const approval = feed.approvalId;
    const body = { action: 'decide', decision, approval_id: approval };
    const isCurrent = await this.runControl(body, '拍板');
    if (isCurrent?.() && feed.approvalId === approval) {
      feed.clearApproval();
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
      btn.textContent = showArchived ? '[arch ✓]' : '[arch]';
    }
    this.deps.refreshThreads();
  }
}
