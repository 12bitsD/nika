import { CONTROL_PATH, IDS, threadApiUrl } from './store.js';

const JSON_HEADERS = { 'Content-Type': 'application/json' };

export class ThreadActions {
  constructor(doc, deps) {
    this.doc = doc;
    this.deps = deps;
  }

  async archiveCurrent() {
    this.deps.closePalette();
    const tk = this.deps.currentThread();
    try {
      const r = await this.deps.api(threadApiUrl(tk, CONTROL_PATH), {
        method: 'POST',
        headers: JSON_HEADERS,
        body: JSON.stringify({ action: 'archive' }),
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok || d.ok === false) {
        this.deps.notify('归档失败: ' + String(r.status) + '；请重试');
        return;
      }
      await this.deps.refreshThreads();
      this.deps.notify('sys: archived · web');
    } catch (err) {
      this.deps.notify('归档失败: 网络错误；请重试');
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
    try {
      const r = await this.deps.api(threadApiUrl(tk, CONTROL_PATH), {
        method: 'POST',
        headers: JSON_HEADERS,
        body: JSON.stringify({
          action: 'decide',
          decision,
          approval_id: approval,
        }),
      });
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
    const model = this.deps.model;
    model.showArchived = !model.showArchived;
    const btn = this.doc.getElementById(IDS.archToggleBtn);
    btn.classList.toggle('active', model.showArchived);
    btn.textContent = model.showArchived ? '[arch ✓]' : '[arch]';
    this.deps.refreshThreads();
  }
}
