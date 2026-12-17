import { postControl } from './controls.js';

const FETCH_DEBOUNCE_MS = 80;

function byId(doc, id) {
  return doc.getElementById(id);
}

function setText(el, text) {
  if (el && el.textContent !== text) {
    el.textContent = text;
  }
}

function setAttr(el, key, val) {
  if (el && el.getAttribute(key) !== val) {
    el.setAttribute(key, val);
  }
}

function finiteNonNeg(v, fallback = 0) {
  const n = Number(v);
  return Number.isFinite(n) && n >= 0 ? n : fallback;
}

function formatTokens(n) {
  const v = finiteNonNeg(n);
  if (v >= 1000000) {
    return (v / 1000000).toFixed(2) + 'M';
  }
  if (v >= 1000) {
    return (v / 1000).toFixed(1) + 'k';
  }
  return String(Math.round(v));
}

function formatRate(rate) {
  if (typeof rate !== 'number' || !Number.isFinite(rate)) {
    return '—';
  }
  const pct = Math.round(Math.min(1, Math.max(0, rate)) * 100);
  return String(pct) + '%';
}

export class ContextHudController {
  constructor(doc, win, hooks) {
    this.doc = doc;
    this.win = win;
    this.hooks = hooks;
    this.target = { threadKey: '', specialist: 'main', sessionId: '' };
    this.reqGen = 0;
    this.abortCtrl = null;
    this.debounceTimer = null;
    this.bySession = new Map();
    this.compacting = false;
    this.popoverOpen = false;
    this.els = {
      btn: byId(doc, 'ctxHudBtn'),
      bar: byId(doc, 'ctxHudBar'),
      fill: byId(doc, 'ctxHudFill'),
      label: byId(doc, 'ctxHudLabel'),
      cache: byId(doc, 'ctxHudCache'),
      mBtn: byId(doc, 'mCtxHudBtn'),
      mLabel: byId(doc, 'mCtxHudLabel'),
      pop: byId(doc, 'ctxHudPopover'),
      popTitle: byId(doc, 'ctxPopTitle'),
      popModel: byId(doc, 'ctxPopModel'),
      popBar: byId(doc, 'ctxPopBar'),
      popFill: byId(doc, 'ctxPopFill'),
      popUsage: byId(doc, 'ctxPopUsage'),
      popThreshold: byId(doc, 'ctxPopThreshold'),
      popCacheLast: byId(doc, 'ctxPopCacheLast'),
      popCacheTotal: byId(doc, 'ctxPopCacheTotal'),
      popTokens: byId(doc, 'ctxPopTokens'),
      popCounts: byId(doc, 'ctxPopCounts'),
      compactBtn: byId(doc, 'ctxCompactBtn'),
    };
    this.bind();
    this.render(null);
  }

  bind() {
    const toggle = (ev) => {
      ev.stopPropagation();
      this.togglePopover();
    };
    this.els.btn?.addEventListener('click', toggle);
    this.els.mBtn?.addEventListener('click', toggle);
    this.els.pop?.addEventListener('click', (ev) => ev.stopPropagation());
    this.els.compactBtn?.addEventListener('click', () => {
      void this.compact();
    });
    this.doc.addEventListener?.('click', () => this.closePopover());
    this.doc.addEventListener?.('visibilitychange', () => {
      if (this.doc.visibilityState === 'hidden') {
        this.abortInFlight();
      } else {
        this.scheduleRefresh(0);
      }
    });
  }

  abortInFlight() {
    if (this.debounceTimer !== null) {
      this.win.clearTimeout(this.debounceTimer);
      this.debounceTimer = null;
    }
    if (this.abortCtrl) {
      this.abortCtrl.abort();
      this.abortCtrl = null;
    }
  }

  reset(threadKey) {
    this.bySession.clear();
    this.closePopover();
    this.setTarget(threadKey, 'main', '');
  }

  setTarget(threadKey, specialist, sessionId) {
    const tk = String(threadKey || '');
    const spec = String(specialist || 'main');
    const sid = String(sessionId || '');
    const prev = this.target;
    if (
      prev.threadKey === tk &&
      prev.specialist === spec &&
      prev.sessionId === sid
    ) {
      return;
    }
    this.target = { threadKey: tk, specialist: spec, sessionId: sid };
    this.reqGen += 1;
    this.abortInFlight();
    const cached = sid ? this.bySession.get(sid) : null;
    this.render(cached);
    this.scheduleRefresh(FETCH_DEBOUNCE_MS);
  }

  scheduleRefresh(delay = FETCH_DEBOUNCE_MS) {
    if (this.debounceTimer !== null) {
      this.win.clearTimeout(this.debounceTimer);
    }
    if (!this.target.threadKey) {
      return;
    }
    this.debounceTimer = this.win.setTimeout(() => {
      this.debounceTimer = null;
      void this.refresh();
    }, delay);
  }

  async refresh() {
    if (this.doc.visibilityState === 'hidden') {
      return;
    }
    const { threadKey, specialist } = this.target;
    if (!threadKey) {
      return;
    }
    const gen = this.reqGen;
    if (this.abortCtrl) {
      this.abortCtrl.abort();
    }
    const ctrl = new AbortController();
    this.abortCtrl = ctrl;
    const url =
      '/api/threads/' +
      encodeURIComponent(threadKey) +
      '/context?specialist=' +
      encodeURIComponent(specialist);
    try {
      const r = await this.hooks.api(url, { signal: ctrl.signal });
      if (!r.ok) {
        return;
      }
      const data = await r.json();
      const cur = this.target;
      if (
        gen !== this.reqGen ||
        threadKey !== cur.threadKey ||
        specialist !== cur.specialist
      ) {
        return;
      }
      this.storeSnapshot(data);
    } catch (err) {
      if (err?.name === 'AbortError') {
        return;
      }
    }
  }

  matchesTarget(data) {
    const sid = String(data?.session_id || '');
    const spec = String(data?.specialist || this.target.specialist);
    return (
      sid === this.target.sessionId && spec === this.target.specialist
    );
  }

  storeSnapshot(data) {
    if (!data || typeof data !== 'object') {
      return;
    }
    const sid = String(data.session_id || '');
    if (sid) {
      const prev = this.bySession.get(sid);
      const prevSeq = finiteNonNeg(prev?.updated_seq);
      const nextSeq = finiteNonNeg(data.updated_seq);
      if (prev && nextSeq > 0 && nextSeq < prevSeq) {
        return;
      }
      this.bySession.delete(sid);
      this.bySession.set(sid, data);
      while (this.bySession.size > 64) {
        const oldest = this.bySession.keys().next().value;
        if (!oldest || oldest === sid) {
          break;
        }
        this.bySession.delete(oldest);
      }
    }
    if (this.matchesTarget(data)) {
      this.render(data);
    }
  }

  applyLive(sessionId, context, { replaying = false, notify = true } = {}) {
    if (replaying || this.hooks.isReplaying?.()) {
      return;
    }
    if (!context || typeof context !== 'object') {
      return;
    }
    const sid = String(sessionId || context.session_id || '');
    if (!sid) {
      return;
    }
    const prev = this.bySession.get(sid);
    const prevSeq = finiteNonNeg(prev?.updated_seq);
    const nextSeq = finiteNonNeg(context.updated_seq);
    if (prev && nextSeq > 0 && nextSeq < prevSeq) {
      return;
    }
    const prevComp = finiteNonNeg(prev?.totals?.compactions);
    const nextComp = finiteNonNeg(context.totals?.compactions);
    this.bySession.set(sid, context);
    if (notify && prev && nextComp > prevComp) {
      this.hooks.notify?.(
        '🗜️ 已整理上下文 ×' + String(nextComp),
        sid,
      );
    }
    if (this.matchesTarget(context)) {
      this.render(context);
    }
  }

  currentSnapshot() {
    const sid = this.target.sessionId;
    return sid ? this.bySession.get(sid) || null : null;
  }

  togglePopover() {
    if (this.popoverOpen) {
      this.closePopover();
      return;
    }
    this.popoverOpen = true;
    this.els.pop?.classList.remove('hidden');
    setAttr(this.els.btn, 'aria-expanded', 'true');
    this.render(this.currentSnapshot(), true);
    this.scheduleRefresh(0);
  }

  closePopover() {
    if (!this.popoverOpen) {
      return;
    }
    this.popoverOpen = false;
    this.els.pop?.classList.add('hidden');
    setAttr(this.els.btn, 'aria-expanded', 'false');
  }

  render(data, forcePopover = false) {
    const used = finiteNonNeg(data?.used_tokens);
    const win = Math.max(1, finiteNonNeg(data?.context_window, 128000));
    const pct = Math.min(100, Math.max(0, Math.round((100 * used) / win)));
    const level = ['normal', 'warn', 'critical'].includes(data?.level)
      ? data.level
      : 'normal';
    const approx = data?.source === 'estimate' && used > 0 ? '≈' : '';
    const lastRate = data?.last_call?.cache_hit_rate;
    const cacheChip =
      typeof lastRate === 'number' && Number.isFinite(lastRate)
        ? '缓存 ' + formatRate(lastRate)
        : '';
    const totals = data?.totals || {};
    const totalTokens = finiteNonNeg(totals.total_tokens);
    const steps = Math.round(finiteNonNeg(totals.steps));
    const turns = Math.round(finiteNonNeg(totals.turns));
    const comps = Math.round(finiteNonNeg(totals.compactions));
    const threshold = Math.round(
      finiteNonNeg(data?.compaction_threshold_tokens, win * 0.75),
    );
    const model = String(data?.model || '');
    const canCompact = Boolean(data?.can_compact) && !this.compacting;
    const pctText = String(pct) + '%';
    const width = pctText;
    const title =
      approx +
      formatTokens(used) +
      ' / ' +
      formatTokens(win) +
      ' tokens · 累计 ' +
      formatTokens(totalTokens) +
      ' · ' +
      String(steps) +
      ' 步';

    if (this.els.btn) {
      this.els.btn.dataset.level = level;
      setAttr(this.els.btn, 'title', title);
    }
    if (this.els.mBtn) {
      this.els.mBtn.dataset.level = level;
      setAttr(this.els.mBtn, 'title', title);
    }
    if (this.els.fill && this.els.fill.style.width !== width) {
      this.els.fill.style.width = width;
    }
    setAttr(this.els.bar, 'aria-valuenow', String(pct));
    setText(this.els.label, this.compacting ? '整理中…' : pctText);
    setText(this.els.cache, cacheChip);
    setText(this.els.mLabel, this.compacting ? '…' : pctText);

    if (!this.popoverOpen && !forcePopover) {
      return;
    }
    if (this.els.pop) {
      this.els.pop.dataset.level = level;
    }
    setText(
      this.els.popTitle,
      this.target.specialist + (data?.has_session ? ' 上下文' : ' · 暂无会话'),
    );
    setText(this.els.popModel, model);
    if (this.els.popFill && this.els.popFill.style.width !== width) {
      this.els.popFill.style.width = width;
    }
    setAttr(this.els.popBar, 'aria-valuenow', String(pct));
    setText(
      this.els.popUsage,
      approx +
        formatTokens(used) +
        ' / ' +
        formatTokens(win) +
        ' (' +
        pctText +
        ')',
    );
    setText(
      this.els.popThreshold,
      data?.source === 'usage+delta'
        ? '自动整理阈值 ' +
            formatTokens(threshold) +
            ' (75%) · 基于上次调用实测'
        : '自动整理阈值 ' + formatTokens(threshold) + ' (75%) · 字节估算',
    );
    setText(this.els.popCacheLast, formatRate(lastRate));
    setText(this.els.popCacheTotal, formatRate(totals.cache_hit_rate));
    setText(
      this.els.popTokens,
      formatTokens(totalTokens) +
        '（入 ' +
        formatTokens(totals.input_tokens) +
        ' / 出 ' +
        formatTokens(totals.output_tokens) +
        '）',
    );
    setText(
      this.els.popCounts,
      String(turns) +
        ' 轮 · ' +
        String(steps) +
        ' 步 · 已整理 ×' +
        String(comps),
    );
    if (this.els.compactBtn) {
      this.els.compactBtn.disabled = !canCompact;
      setText(
        this.els.compactBtn,
        this.compacting
          ? '正在整理上下文…'
          : data?.can_compact
            ? '整理上下文 (/compact)'
            : '整理上下文（空闲时可用）',
      );
    }
  }

  async compact() {
    if (this.compacting || !this.target.threadKey) {
      return null;
    }
    this.compacting = true;
    this.render(this.currentSnapshot(), true);
    try {
      const r = await postControl(
        this.target.threadKey,
        { action: 'compact', target: this.target.specialist },
        this.hooks.api,
      );
      const data = await r.json().catch(() => ({}));
      if (r.ok && data.ok && data.context) {
        this.storeSnapshot(data.context);
      } else if (!r.ok || data.action !== 'compact') {
        this.hooks.notify?.(
          '整理失败: ' + (data.error || String(r.status)),
          this.target.sessionId,
        );
      }
      return data;
    } catch {
      this.hooks.notify?.('整理失败：网络错误', this.target.sessionId);
      return null;
    } finally {
      this.compacting = false;
      this.render(this.currentSnapshot(), true);
    }
  }

  async clear(rawTarget = '') {
    if (!this.target.threadKey) {
      return null;
    }
    const target = String(rawTarget || '').trim() || this.target.specialist;
    try {
      const r = await this.hooks.api(
        `/api/threads/${encodeURIComponent(this.target.threadKey)}/control`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ action: 'clear', target }),
        },
      );
      const data = await r.json().catch(() => ({}));
      if (r.ok && data.ok && data.action === 'clear' && data.context) {
        this.storeSnapshot(data.context);
        return data;
      }
      this.hooks.notify?.(
        '清空失败: ' + (data.error || String(r.status)),
        this.target.sessionId,
      );
      return data;
    } catch {
      this.hooks.notify?.('清空失败：网络错误', this.target.sessionId);
      return null;
    }
  }
}
