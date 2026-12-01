import { postControl } from './controls.js';
import { IDS } from './store.js';

export class ThreadActions {
  constructor(doc, deps) {
    this.doc = doc;
    this.deps = deps;
  }

  async archiveCurrent() {
    this.deps.closePalette();
    const tk = this.deps.currentThread();
    const gen = this.deps.session.generation;
    const isCurrent = () => {
      const sameThread = this.deps.currentThread() === tk;
      return sameThread && this.deps.session.generation === gen;
    };
    try {
      const r = await postControl(tk, { action: 'archive' }, this.deps.api);
      const d = await r.json().catch(() => ({}));
      if (!r.ok || d.ok === false) {
        if (isCurrent()) {
          this.deps.notify('归档失败: ' + String(r.status) + '；请重试');
        }
        return;
      }
      await this.deps.refreshThreads();
      if (isCurrent()) {
        this.deps.notify('sys: archived · web');
      }
    } catch (err) {
      if (isCurrent()) {
        this.deps.notify('归档失败: 网络错误；请重试');
      }
    }
  }

  async decide(decision) {
    const feed = this.deps.feed;
    const approval = feed.approvalId;
    const tk = this.deps.currentThread();
    const gen = this.deps.session.generation;
    const isCurrent = () => {
      const sameThread = this.deps.currentThread() === tk;
      return sameThread && this.deps.session.generation === gen;
    };
    const body = { action: 'decide', decision, approval_id: approval };
    try {
      const r = await postControl(tk, body, this.deps.api);
      const d = await r.json().catch(() => ({}));
      if (!r.ok || !d.ok) {
        if (isCurrent()) {
          this.deps.notify('拍板失败: ' + String(r.status) + '；请重试');
        }
        return;
      }
      if (isCurrent() && feed.approvalId === approval) {
        feed.clearApproval();
      }
    } catch (err) {
      if (isCurrent()) {
        this.deps.notify('拍板失败: 网络错误；请重试');
      }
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
