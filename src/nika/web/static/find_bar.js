import { isImeComposing } from './controls.js';

const FIND_DEBOUNCE_MS = 180;
const MAX_LOAD_EARLIER_PAGES = 200;

export function appendHighlightedText(doc, host, text, start, end, markClass = 'find-hit') {
  const raw = String(text || '');
  const s = Math.max(0, Math.min(Number(start) || 0, raw.length));
  const e = Math.max(s, Math.min(Number(end) || 0, raw.length));
  if (e > s) {
    host.appendChild(doc.createTextNode(raw.slice(0, s)));
    const mark = doc.createElement('mark');
    mark.className = markClass;
    mark.textContent = raw.slice(s, e);
    host.appendChild(mark);
    host.appendChild(doc.createTextNode(raw.slice(e)));
  } else {
    host.textContent = raw;
  }
  return host;
}

function shouldSkipNode(node) {
  let cur = node.parentNode;
  while (cur) {
    if (cur.nodeType === 1) {
      const tag = (cur.tagName || '').toLowerCase();
      if (
        tag === 'script' || tag === 'style' || tag === 'button' ||
        tag === 'mark' || tag === 'textarea' || tag === 'input' ||
        cur.classList?.contains('find-tool-hit')
      ) {
        return true;
      }
    }
    cur = cur.parentNode;
  }
  return false;
}

function buildFoldedText(value, matchCase) {
  if (matchCase) {
    return { hay: value, map: null };
  }
  // Map each folded UTF-16 code unit back to its original UTF-16 offset so
  // expanding characters (e.g. 'İ' -> 'i\u0307') never shift <mark> slices.
  let hay = '';
  const map = [];
  let offset = 0;
  for (const ch of value) {
    const folded = ch.toLowerCase();
    hay += folded;
    for (let i = 0; i < folded.length; i += 1) {
      map.push(offset);
    }
    offset += ch.length;
  }
  map.push(offset);
  return { hay, map };
}

export function highlightTextNodes(doc, root, query, matchCase = false) {
  if (!root || !query || typeof doc.createTreeWalker !== 'function') {
    return [];
  }
  const needle = matchCase ? query : query.toLowerCase();
  if (!needle) {
    return [];
  }
  const walker = doc.createTreeWalker(root, 4, null);
  const targets = [];
  let node = walker.nextNode();
  while (node) {
    const value = node.nodeValue || '';
    if (value && !shouldSkipNode(node)) {
      const { hay, map } = buildFoldedText(value, matchCase);
      if (hay.includes(needle)) {
        targets.push({ textNode: node, value, hay, map });
      }
    }
    node = walker.nextNode();
  }
  const marks = [];
  for (const { textNode, value, hay, map } of targets) {
    const frag = doc.createDocumentFragment();
    let cursor = 0;
    let idx = hay.indexOf(needle);
    while (idx !== -1) {
      const start = map ? map[idx] : idx;
      const endFolded = idx + needle.length;
      const end = map ? (map[endFolded] ?? value.length) : endFolded;
      if (end <= start) {
        idx = hay.indexOf(needle, endFolded);
        continue;
      }
      if (start > cursor) {
        frag.appendChild(doc.createTextNode(value.slice(cursor, start)));
      }
      const mark = doc.createElement('mark');
      mark.className = 'find-hit';
      mark.textContent = value.slice(start, end);
      frag.appendChild(mark);
      marks.push(mark);
      cursor = end;
      idx = hay.indexOf(needle, endFolded);
    }
    if (cursor < value.length) {
      frag.appendChild(doc.createTextNode(value.slice(cursor)));
    }
    textNode.parentNode?.replaceChild(frag, textNode);
  }
  return marks;
}

export class FindBar {
  constructor(doc, els, hooks) {
    this.doc = doc;
    this.els = els;
    this.hooks = hooks;
    this.hits = [];
    this.activeIdx = -1;
    this.partial = false;
    this.reason = '';
    this.matchCase = false;
    this.threadKey = '';
    this.seq = 0;
    this.jumpSeq = 0;
    this.abort = null;
    this.timer = null;
    this.flashTimer = null;
    this.flashedEl = null;
    this.toolCard = null;
    this.previousFocus = null;
    this.bindEvents();
  }

  bindEvents() {
    const { input, prev, next, caseBtn, closeBtn } = this.els;
    input?.addEventListener('input', () => this.scheduleSearch());
    input?.addEventListener('keydown', (e) => {
      if (isImeComposing(e)) {
        return;
      }
      if (e.key === 'Enter') {
        e.preventDefault();
        this.step(e.shiftKey ? -1 : 1);
      } else if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation?.();
        this.close();
      }
    });
    if (prev) {
      prev.onclick = () => this.step(-1);
    }
    if (next) {
      next.onclick = () => this.step(1);
    }
    if (caseBtn) {
      caseBtn.onclick = () => {
        this.matchCase = !this.matchCase;
        caseBtn.classList.toggle('active', this.matchCase);
        caseBtn.setAttribute('aria-pressed', String(this.matchCase));
        this.scheduleSearch(0);
      };
    }
    if (closeBtn) {
      closeBtn.onclick = () => this.close();
    }
  }

  isOpen() {
    return Boolean(this.els.root && !this.els.root.classList.contains('hidden'));
  }

  query() {
    return this.els.input?.value || '';
  }

  open({ query, select = true, immediate = false } = {}) {
    const tk = this.hooks.currentThread();
    if (!tk) {
      return;
    }
    if (!this.isOpen()) {
      this.previousFocus = this.doc.activeElement || null;
    }
    this.threadKey = tk;
    this.els.root.classList.remove('hidden');
    if (query !== undefined && this.els.input) {
      this.els.input.value = query;
    }
    this.els.input?.focus();
    if (select) {
      this.els.input?.select?.();
    }
    if (this.query().trim()) {
      this.scheduleSearch(immediate ? 0 : FIND_DEBOUNCE_MS);
    } else {
      this.clearResults();
    }
  }

  close({ restoreFocus = true } = {}) {
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
    this.seq += 1;
    this.jumpSeq += 1;
    this.abort?.abort();
    this.abort = null;
    this.els.root?.classList.add('hidden');
    this.clearHighlights();
    this.clearResults();
    const prev = this.previousFocus;
    this.previousFocus = null;
    if (restoreFocus) {
      const composer = this.doc.getElementById('msgInput');
      const target =
        prev && prev.isConnected !== false && typeof prev.focus === 'function'
          ? prev
          : composer;
      target?.focus?.();
    }
  }

  onThreadChange(tk) {
    this.jumpSeq += 1;
    this.clearHighlights();
    if (!this.isOpen()) {
      return;
    }
    this.threadKey = tk;
    this.clearResults();
    if (tk && this.query().trim()) {
      this.scheduleSearch(0);
    }
  }

  scheduleSearch(delay = FIND_DEBOUNCE_MS) {
    if (this.timer !== null) {
      clearTimeout(this.timer);
    }
    this.timer = setTimeout(() => {
      this.timer = null;
      void this.runSearch();
    }, delay);
  }

  clearResults() {
    this.hits = [];
    this.activeIdx = -1;
    this.partial = false;
    this.reason = '';
    this.renderStatus();
  }

  renderStatus(override = '') {
    const { count, status } = this.els;
    if (override) {
      if (count) {
        count.textContent = override;
      }
      return;
    }
    const q = this.isOpen() ? this.query().trim() : '';
    let text = '';
    if (q) {
      if (!this.hits.length) {
        text = this.reason === 'timeout' ? '搜索超时，请细化关键词' : '无结果';
      } else {
        const suffix = this.partial ? '+' : '';
        text = `${this.activeIdx + 1} / ${this.hits.length}${suffix}`;
      }
    }
    if (count) {
      count.textContent = text;
    }
    if (status) {
      status.textContent =
        this.partial && this.hits.length
          ? this.reason === 'timeout'
            ? '搜索超时，仅显示部分命中'
            : '结果较多，可细化关键词'
          : '';
    }
  }

  async runSearch() {
    const q = this.query();
    const tk = this.hooks.currentThread();
    this.threadKey = tk;
    const seq = ++this.seq;
    this.abort?.abort();
    if (!q.trim() || !tk) {
      this.clearHighlights();
      this.clearResults();
      return [];
    }
    const controller = new AbortController();
    this.abort = controller;
    const params = new URLSearchParams({
      thread_key: tk,
      q,
      limit: '500',
    });
    if (this.matchCase) {
      params.set('match_case', '1');
    }
    this.renderStatus('搜索中…');
    let data = null;
    try {
      const resp = await this.hooks.api('/api/search?' + params.toString(), {
        signal: controller.signal,
      });
      if (controller.signal.aborted || seq !== this.seq) {
        return [];
      }
      if (!resp.ok) {
        this.clearHighlights();
        this.renderStatus('搜索失败');
        return [];
      }
      data = await resp.json();
    } catch (err) {
      if (seq !== this.seq || err?.name === 'AbortError') {
        return [];
      }
      this.clearHighlights();
      this.renderStatus('搜索失败');
      return [];
    }
    if (seq !== this.seq || tk !== this.hooks.currentThread()) {
      return [];
    }
    this.clearHighlights();
    this.hits = Array.isArray(data?.hits) ? data.hits : [];
    this.partial = Boolean(data?.partial);
    this.reason = String(data?.reason || '');
    this.activeIdx = this.hits.length ? 0 : -1;
    this.renderStatus();
    if (this.hits.length) {
      void this.jumpTo(0);
    }
    return this.hits;
  }

  step(delta) {
    if (!this.hits.length) {
      return;
    }
    const len = this.hits.length;
    const base = this.activeIdx < 0 ? 0 : this.activeIdx;
    void this.jumpTo((base + delta + len) % len);
  }

  async reveal(hit, query) {
    const tk = hit.thread_key || this.hooks.currentThread();
    if (!this.isOpen()) {
      this.previousFocus = this.doc.activeElement || null;
    }
    this.threadKey = tk;
    this.els.root.classList.remove('hidden');
    if (this.els.input && query !== undefined) {
      this.els.input.value = query;
    }
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
    await this.runSearch();
    let idx = this.hits.findIndex((h) => h.doc_id === hit.doc_id);
    if (idx < 0) {
      idx = 0;
    }
    if (this.hits.length) {
      await this.jumpTo(idx);
    }
  }

  findDomAnchor(hit) {
    const feedEl = this.doc.getElementById?.('feed');
    if (!feedEl?.querySelector) {
      return null;
    }
    const seq = Number(hit?.event_seq);
    if (Number.isFinite(seq) && seq > 0) {
      const bySeq = feedEl.querySelector(`[data-event-seq="${seq}"]`);
      if (bySeq) {
        return bySeq;
      }
    }
    if (hit?.task_id) {
      const safeId = String(hit.task_id).replace(/"/g, '\\"');
      const byTask = feedEl.querySelector(`[data-task-id="${safeId}"]`);
      if (byTask) {
        return byTask;
      }
    }
    const turn = Number(hit?.turn);
    if (Number.isFinite(turn) && turn > 0) {
      return feedEl.querySelector(`[data-turn="${turn}"]`);
    }
    return null;
  }

  async revealAnchor(hit, query = '') {
    const q = String(query || '').trim();
    if (q && hit?.doc_id) {
      await this.reveal(hit, q);
      return;
    }
    const jseq = ++this.jumpSeq;
    this.clearHighlights();
    const view = await this.ensureTurnLoaded(hit, jseq);
    if (jseq !== this.jumpSeq) {
      return;
    }
    const feed = this.hooks.getFeed();
    if (feed?.scroller) {
      feed.scroller.pinned = false;
    }
    let target = this.findDomAnchor(hit);
    if (!target && view) {
      view.flushDeferredBody?.();
      view.ensureBody?.();
      target =
        hit.kind === 'user'
          ? view.userInputs?.[0]?.el || view.root
          : view.body || view.root;
    }
    if (!target) {
      return;
    }
    this.flash(target);
    if (typeof target.scrollIntoView === 'function') {
      const center = () => {
        if (jseq === this.jumpSeq && target.isConnected !== false) {
          target.scrollIntoView({ behavior: 'instant', block: 'center' });
        }
      };
      if (feed?.scroller?.runProgrammatic) {
        feed.scroller.runProgrammatic(center);
      } else {
        center();
      }
      const raf =
        this.win?.requestAnimationFrame || globalThis.requestAnimationFrame;
      raf?.(() => {
        if (jseq === this.jumpSeq) {
          center();
        }
      });
    }
  }

  clearHighlights() {
    const marks = this.doc.querySelectorAll('#feed mark.find-hit');
    const parents = new Set();
    for (const mark of marks) {
      const parent = mark.parentNode;
      if (!parent) {
        continue;
      }
      parents.add(parent);
      const text = this.doc.createTextNode
        ? this.doc.createTextNode(mark.textContent || '')
        : null;
      if (text) {
        parent.replaceChild(text, mark);
      } else {
        mark.remove?.();
      }
    }
    for (const parent of parents) {
      parent.normalize?.();
    }
    if (this.toolCard) {
      this.toolCard.remove?.();
      this.toolCard = null;
    }
    if (this.flashTimer) {
      clearTimeout(this.flashTimer);
      this.flashTimer = null;
    }
    if (this.flashedEl) {
      this.flashedEl.classList.remove('is-anchor-target');
      this.flashedEl = null;
    }
  }

  flash(el) {
    if (!el) {
      return;
    }
    if (this.flashedEl) {
      this.flashedEl.classList.remove('is-anchor-target');
    }
    el.classList.add('is-anchor-target');
    this.flashedEl = el;
    this.flashTimer = setTimeout(() => {
      el.classList.remove('is-anchor-target');
      this.flashTimer = null;
    }, 1600);
  }

  async ensureTurnLoaded(hit, jseq) {
    const feed = this.hooks.getFeed();
    const nav = this.hooks.getNav();
    const agentBar = this.hooks.getAgentBar?.();
    if (
      agentBar &&
      hit.specialist &&
      agentBar.focus &&
      agentBar.focus !== hit.specialist
    ) {
      await agentBar.switchTo(hit.specialist);
      if (jseq !== this.jumpSeq) {
        return null;
      }
    }
    if (!hit.task_id) {
      return this.findDomAnchor(hit)
        ? { root: this.findDomAnchor(hit) }
        : null;
    }
    for (let i = 0; i < MAX_LOAD_EARLIER_PAGES; i += 1) {
      if (feed.turns.has(hit.task_id)) {
        return feed.turns.get(hit.task_id);
      }
      if (this.findDomAnchor(hit)) {
        return { root: this.findDomAnchor(hit) };
      }
      const oldest = feed.oldestTurnId?.();
      if (!oldest || !feed.loadMoreBtn || !nav?.loadEarlier) {
        break;
      }
      this.renderStatus('正在加载历史轮次…');
      const prevOrdinal = Number(feed.historyMeta?.oldest_ordinal);
      let failed = false;
      try {
        await nav.loadEarlier(oldest);
      } catch (err) {
        if (err?.name !== 'AbortError') {
          failed = true;
        }
      }
      if (jseq !== this.jumpSeq) {
        return null;
      }
      if (feed.turns.has(hit.task_id)) {
        return feed.turns.get(hit.task_id);
      }
      const nextOldest = feed.oldestTurnId?.();
      const nextOrdinal = Number(feed.historyMeta?.oldest_ordinal);
      const progressedByOrdinal =
        Number.isFinite(prevOrdinal) &&
        Number.isFinite(nextOrdinal) &&
        nextOrdinal < prevOrdinal;
      if (failed || (!progressedByOrdinal && nextOldest === oldest && feed.loadMoreBtn)) {
        this.loadFailed = true;
        break;
      }
      if (!nextOldest || !feed.loadMoreBtn) {
        break;
      }
    }
    return feed.turns.get(hit.task_id) || null;
  }

  renderToolHit(view, hit) {
    const steps = view.steps;
    steps.box?.classList.remove('hidden');
    steps.list?.classList.remove('hidden');
    steps.render?.();
    const info = steps.byNum?.get(hit.step);
    const children = steps.list?.children || [];
    const row = info?.row || children[children.length - 1] || steps.toggle;
    const card = this.doc.createElement('div');
    card.className = 'find-tool-hit';
    const meta = this.doc.createElement('div');
    meta.className = 'find-tool-hit-meta';
    meta.textContent =
      (hit.kind === 'tool_call' ? '工具调用参数' : '工具输出') +
      ` · step ${hit.step}` +
      (hit.truncated ? '（已截断）' : '');
    const body = this.doc.createElement('div');
    body.className = 'find-tool-hit-body';
    appendHighlightedText(
      this.doc,
      body,
      hit.snippet,
      hit.hl_start,
      hit.hl_end,
      'find-hit active',
    );
    card.append(meta, body);
    if (row?.parentNode) {
      row.parentNode.insertBefore(card, row.nextSibling || null);
    } else {
      steps.list?.appendChild(card);
    }
    this.toolCard = card;
    this.flash(row);
    return body.querySelector?.('mark') || card;
  }

  async jumpTo(idx) {
    const hit = this.hits[idx];
    if (!hit) {
      return;
    }
    this.activeIdx = idx;
    this.loadFailed = false;
    this.renderStatus();
    const jseq = ++this.jumpSeq;
    const view = await this.ensureTurnLoaded(hit, jseq);
    if (!view || jseq !== this.jumpSeq) {
      if (jseq === this.jumpSeq) {
        if (this.loadFailed) {
          this.clearHighlights();
          this.renderStatus('历史加载失败，请重试');
        } else {
          this.renderStatus();
        }
      }
      return;
    }
    this.renderStatus();
    this.clearHighlights();
    const feed = this.hooks.getFeed();
    if (feed?.scroller) {
      feed.scroller.pinned = false;
    }
    const q = this.query();
    let target = null;
    if (hit.kind === 'user') {
      const marks = [];
      for (const input of view.userInputs || []) {
        marks.push(...highlightTextNodes(this.doc, input.el, q, this.matchCase));
      }
      target = marks[0] || view.userInputs?.[0]?.el || view.root;
      this.flash(view.userInputs?.[0]?.el || view.root);
    } else if (hit.kind === 'assistant' || hit.kind === 'final') {
      view.flushDeferredBody?.();
      view.ensureBody?.();
      if (view.body?.classList.contains('is-collapsed')) {
        view.longExpanded = true;
        view.syncLongReply?.(view.composeText(), false);
      }
      const marks = highlightTextNodes(this.doc, view.body, q, this.matchCase);
      target = marks[0] || view.body || view.root;
      this.flash(view.body || view.root);
    } else {
      target = this.renderToolHit(view, hit);
    }
    if (target && typeof target.scrollIntoView === 'function') {
      feed?.scroller?.cancelAnchorSettle?.();
      if (feed?.scroller) {
        feed.scroller.pinned = false;
      }
      const center = () => {
        if (jseq === this.jumpSeq && target.isConnected !== false) {
          target.scrollIntoView({ behavior: 'instant', block: 'center' });
        }
      };
      if (feed?.scroller?.runProgrammatic) {
        feed.scroller.runProgrammatic(center);
      } else {
        center();
      }
      // Offscreen content-visibility:auto turns materialize during the jump;
      // re-center once after layout settles so the hit stays in the viewport.
      const raf = this.win?.requestAnimationFrame || globalThis.requestAnimationFrame;
      raf?.(() => {
        if (feed?.scroller?.runProgrammatic) {
          feed.scroller.runProgrammatic(center);
        } else {
          center();
        }
      });
    }
  }
}
