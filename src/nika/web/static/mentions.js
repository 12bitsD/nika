import { isImeComposing } from './controls.js';
import {
  findMentionTrigger,
  formatMentionToken,
  parseMentionTokens,
  sanitizeMentionLabel,
  tokenBeforeCaret,
} from './mention_tokens.js';
import { buildFilePaletteItems } from './palette_items.js';
import { AGENTS } from './store.js';

export {
  findMentionTrigger,
  formatMentionToken,
  parseMentionTokens,
  sanitizeMentionLabel,
  tokenBeforeCaret,
};

const DEBOUNCE_MS = 130;
const CACHE_TTL_MS = 5000;
const CACHE_MAX = 64;

function threadMatches(row, q) {
  if (!q) {
    return true;
  }
  const hay = [
    row.title || '',
    row.custom_title || '',
    row.thread_key || '',
  ]
    .join(' ')
    .toLowerCase();
  return hay.includes(q);
}

function toThreadItem(row) {
  const key = String(row.thread_key || '');
  const title = row.custom_title || row.title || key;
  return {
    kind: 'thread',
    id: key,
    threadKey: key,
    label: title,
    title,
    hint: row.archived_at ? '已归档' : row.source || 'web',
    archived: Boolean(row.archived_at),
  };
}

export class MentionController {
  constructor(doc, composer, hooks) {
    this.doc = doc;
    this.composer = composer;
    this.hooks = hooks;
    this.menu = doc.getElementById('mentionMenu');
    this.refBar = doc.getElementById('refBar');
    this.trigger = null;
    this.items = [];
    this.activeIdx = 0;
    this.isOpenFlag = false;
    this._composing = false;
    this._dismissed = null;
    this._suppressOpen = false;
    this._reqSeq = 0;
    this._epoch = 0;
    this._abort = null;
    this._timer = null;
    this._fileCache = new Map();
    this._remoteThreads = [];
    this._chipSig = '';
  }

  isOpen() {
    return this.isOpenFlag;
  }

  setComposing(flag) {
    this._composing = Boolean(flag);
    if (!this._composing) {
      this.composer.updateChrome();
    }
  }

  onCaretMove() {
    if (this.isOpenFlag) {
      this.composer.updateChrome();
    }
  }

  onWorkspaceChange() {
    this._epoch += 1;
    this._fileCache.clear();
    if (this.isOpenFlag) {
      this._scheduleFetch(true);
    }
  }

  resetForThread() {
    this._epoch += 1;
    this._suppressOpen = true;
    this.composer._mentionPrevSpec = null;
    this.composer._mentionAgent = null;
    this.hide();
  }

  noteInput() {
    this._suppressOpen = false;
  }

  hide() {
    this._reqSeq += 1;
    if (this._abort) {
      this._abort.abort();
      this._abort = null;
    }
    if (this._timer) {
      clearTimeout(this._timer);
      this._timer = null;
    }
    this.isOpenFlag = false;
    this.trigger = null;
    this.menu?.classList.add('hidden');
    const input = this.composer.input;
    input.setAttribute('aria-expanded', 'false');
    input.removeAttribute?.('aria-activedescendant');
    input.setAttribute('aria-controls', 'slashMenu');
  }

  syncTrigger() {
    const input = this.composer.input;
    const val = input.value;
    const idle =
      !val.includes('@') &&
      !this.isOpenFlag &&
      !this._chipSig &&
      !this.composer._mentionPrevSpec;
    if (idle) {
      return false;
    }
    const caret =
      input.selectionStart === input.selectionEnd
        ? input.selectionStart
        : -1;
    const focused =
      !this.doc.activeElement || this.doc.activeElement === input;
    const trig =
      this._composing || !focused || this._suppressOpen
        ? null
        : findMentionTrigger(val, caret ?? -1);
    const sameDismiss =
      trig &&
      this._dismissed &&
      this._dismissed.start === trig.start &&
      this._dismissed.val === val &&
      this._dismissed.caret === caret;
    if (trig && !sameDismiss) {
      this._dismissed = null;
      const changed =
        !this.trigger ||
        this.trigger.start !== trig.start ||
        this.trigger.query !== trig.query;
      this.trigger = trig;
      this.hooks.hideSlash?.();
      this.isOpenFlag = true;
      this._remoteThreads = [];
      if (changed) {
        this.activeIdx = 0;
        this._scheduleFetch(true);
      }
      this._renderMenu();
    } else {
      this.hide();
    }
    this.renderChips();
    this._syncAgentRouting();
    return this.isOpenFlag;
  }

  _cachedFiles(q) {
    const key = (this.composer.workspace || '') + '\0' + q;
    const hit = this._fileCache.get(key);
    if (!hit || Date.now() - hit.at > CACHE_TTL_MS) {
      return null;
    }
    return hit.files;
  }

  _collectItems() {
    const q = (this.trigger?.query || '').toLowerCase();
    const items = [];
    for (const agent of AGENTS) {
      if (!q || agent.toLowerCase().includes(q)) {
        items.push({
          kind: 'agent',
          id: agent,
          agent,
          label: '@' + agent,
          title: agent,
          hint: '发送给 ' + agent,
          section: '分身',
        });
      }
    }
    const localRows = this.hooks.threads?.() || [];
    const seen = new Set();
    const rows = [];
    for (const row of [...localRows, ...this._remoteThreads]) {
      const key = String(row.thread_key || '');
      if (!key || seen.has(key) || !threadMatches(row, q)) {
        continue;
      }
      seen.add(key);
      rows.push(row);
    }
    rows.sort((a, b) => Number(Boolean(a.archived_at)) - Number(Boolean(b.archived_at)));
    for (const row of rows.slice(0, 6)) {
      items.push({ ...toThreadItem(row), section: '近期会话' });
    }
    const files = this._cachedFiles(this.trigger?.query || '') || [];
    for (const f of files.slice(0, 10)) {
      items.push({
        kind: 'file',
        id: 'file:' + f.ref,
        ref: f.ref,
        label: f.name,
        title: f.ref,
        hint: f.dir || '.',
        section: '文件',
      });
    }
    return items;
  }

  _scheduleFetch(bump) {
    if (bump) {
      this._reqSeq += 1;
    }
    if (this._abort) {
      this._abort.abort();
      this._abort = null;
    }
    if (this._timer) {
      clearTimeout(this._timer);
    }
    const seq = this._reqSeq;
    const epoch = this._epoch;
    const q = this.trigger?.query || '';
    this._timer = setTimeout(() => {
      void this._fetchRemote(seq, epoch, q);
    }, DEBOUNCE_MS);
  }

  async _fetchRemote(seq, epoch, q) {
    if (!this.isOpenFlag || seq !== this._reqSeq || epoch !== this._epoch) {
      return;
    }
    const ws = this.composer.workspace || '';
    const needThreads = q.length >= 2 && this._collectItems().filter(
      (it) => it.kind === 'thread'
    ).length < 5;
    const ctrl = new AbortController();
    this._abort = ctrl;
    const fresh = () => {
      return (
        this.isOpenFlag &&
        seq === this._reqSeq &&
        epoch === this._epoch &&
        this.trigger?.query === q
      );
    };
    const wsApi = this.hooks.workspaceApi?.();
    if (wsApi?.setThread && this.hooks.currentThread) {
      wsApi.setThread(this.hooks.currentThread());
    }
    const filesPromise = wsApi?.fileIndex
      ? Promise.resolve(wsApi.fileIndex())
          .then((d) => {
            if (!d || !Array.isArray(d.files)) return null;
            const ranked = buildFilePaletteItems(d.files, q).slice(0, 12);
            return {
              files: ranked.map((it) => ({
                ref: it.path,
                name: it.label,
                dir: it.hint,
              })),
            };
          })
          .catch(() => null)
      : Promise.resolve(null);
    const jobs = [filesPromise];
    if (needThreads) {
      const tp = new URLSearchParams({ q, limit: '10' });
      jobs.push(
        this.hooks
          .api('/api/threads?' + tp.toString(), { signal: ctrl.signal })
          .then((r) => (r.ok ? r.json() : null))
          .catch(() => null),
      );
    }
    const [fileData, threadData] = await Promise.all(jobs);
    if (!fresh()) {
      return;
    }
    if (fileData && Array.isArray(fileData.files)) {
      const key = ws + '\0' + q;
      this._fileCache.delete(key);
      this._fileCache.set(key, { at: Date.now(), files: fileData.files });
      while (this._fileCache.size > CACHE_MAX) {
        const oldest = this._fileCache.keys().next().value;
        this._fileCache.delete(oldest);
      }
    }
    if (threadData && Array.isArray(threadData.threads)) {
      this._remoteThreads = threadData.threads;
    }
    this._renderMenu();
  }

  _renderMenu() {
    if (!this.menu || !this.isOpenFlag) {
      return;
    }
    this.items = this._collectItems();
    if (this.activeIdx >= this.items.length) {
      this.activeIdx = Math.max(0, this.items.length - 1);
    }
    const frag = this.doc.createDocumentFragment
      ? this.doc.createDocumentFragment()
      : this.menu;
    if (frag === this.menu) {
      this.menu.replaceChildren();
    }
    let lastSection = '';
    this.items.forEach((item, idx) => {
      if (item.section !== lastSection) {
        lastSection = item.section;
        const sec = this.doc.createElement('div');
        sec.className = 'palette-section mention-sec';
        sec.textContent = lastSection;
        frag.appendChild(sec);
      }
      const active = idx === this.activeIdx;
      const row = this.doc.createElement('div');
      row.id = 'mention-opt-' + String(idx);
      row.className = 'slash-item mention-item' + (active ? ' active' : '');
      row.setAttribute('role', 'option');
      row.setAttribute('aria-selected', active ? 'true' : 'false');
      const label = this.doc.createElement('span');
      label.className = 'cmd mention-label';
      label.textContent = sanitizeMentionLabel(item.label);
      const hint = this.doc.createElement('span');
      hint.className = 'muted mention-hint';
      hint.textContent = sanitizeMentionLabel(item.hint);
      row.append(label, hint);
      row.onmousedown = (e) => {
        e.preventDefault();
        this.pick(idx);
      };
      row.onmouseenter = () => {
        if (this.activeIdx !== idx) {
          this.activeIdx = idx;
          this._paintActive();
        }
      };
      frag.appendChild(row);
    });
    if (!this.items.length) {
      const empty = this.doc.createElement('div');
      empty.className = 'slash-item mention-empty muted';
      empty.textContent = '无匹配的文件、会话或分身';
      frag.appendChild(empty);
    }
    if (frag !== this.menu) {
      this.menu.replaceChildren(frag);
    }
    this.menu.classList.remove('hidden');
    this._syncAria();
  }

  _syncAria() {
    const input = this.composer.input;
    input.setAttribute('aria-controls', 'mentionMenu');
    input.setAttribute('aria-expanded', 'true');
    if (this.items.length) {
      const id = 'mention-opt-' + String(this.activeIdx);
      input.setAttribute('aria-activedescendant', id);
    } else {
      input.removeAttribute?.('aria-activedescendant');
    }
  }

  _paintActive() {
    const rows = this.menu.querySelectorAll('.mention-item');
    rows.forEach((row, idx) => {
      const active = idx === this.activeIdx;
      row.classList.toggle('active', active);
      row.setAttribute('aria-selected', active ? 'true' : 'false');
      if (active) {
        row.scrollIntoView?.({ block: 'nearest' });
      }
    });
    this._syncAria();
  }

  move(delta) {
    if (!this.items.length) {
      return;
    }
    const n = this.items.length;
    this.activeIdx = (this.activeIdx + delta + n) % n;
    this._paintActive();
  }

  pick(index) {
    const item = this.items[index];
    const input = this.composer.input;
    const trig =
      this.trigger || findMentionTrigger(input.value, input.selectionStart);
    if (!item || !trig) {
      return;
    }
    const val = input.value;
    const raw = formatMentionToken(item);
    const wantId =
      item.kind === 'file'
        ? 'file:' + item.ref
        : item.kind === 'thread'
          ? 'thread:' + item.threadKey
          : 'agent:' + item.agent;
    const existing = parseMentionTokens(val).find((t) => {
      const outside = t.end <= trig.start || t.start >= trig.end;
      return t.id === wantId && outside;
    });
    if (item.kind === 'agent') {
      this._applyAgentPick(item.agent);
    }
    if (existing) {
      input.value = val.slice(0, trig.start) + val.slice(trig.end);
      input.setSelectionRange(trig.start, trig.start);
    } else {
      const after = val.slice(trig.end);
      const hasTrail = after.startsWith(' ') || after.startsWith('\n');
      const insert = hasTrail ? raw : raw + ' ';
      const nextCaret = trig.start + insert.length + (hasTrail ? 1 : 0);
      input.value = val.slice(0, trig.start) + insert + after;
      input.setSelectionRange(nextCaret, nextCaret);
    }
    this.hide();
    this.composer.updateChrome();
    input.focus();
  }

  _applyAgentPick(agent) {
    if (!this.composer._mentionAgent) {
      this.composer._mentionPrevSpec = this.composer.specialist;
    }
    this.composer._mentionAgent = agent;
    this.composer.setSpecialist(agent);
    this.hooks.switchAgent?.(agent);
  }

  hasAgentToken() {
    return parseMentionTokens(this.composer.input.value).some(
      (t) => t.kind === 'agent'
    );
  }

  restoreFailedRouting(sentAgent, sentPrevSpec) {
    const restored = sentAgent && parseMentionTokens(
      this.composer.input.value
    ).some((t) => t.kind === 'agent' && t.agent === sentAgent);
    if (!restored) {
      return;
    }
    if (!this.composer._mentionAgent) {
      this.composer._mentionAgent = sentAgent;
      this.composer._mentionPrevSpec = sentPrevSpec;
    } else if (sentPrevSpec) {
      this.composer._mentionPrevSpec = sentPrevSpec;
    }
  }

  _syncAgentRouting() {
    const prev = this.composer._mentionPrevSpec;
    const routed = this.composer._mentionAgent;
    if (!prev || !routed || this.composer._mentionSending > 0) {
      return;
    }
    const agents = parseMentionTokens(this.composer.input.value).filter(
      (t) => t.kind === 'agent'
    );
    if (this.composer.specialist !== routed) {
      if (!agents.length) {
        this.composer._mentionPrevSpec = null;
        this.composer._mentionAgent = null;
      }
      return;
    }
    if (!agents.length) {
      this.composer._mentionPrevSpec = null;
      this.composer._mentionAgent = null;
      this.composer.setSpecialist(prev);
      this.hooks.switchAgent?.(prev);
      return;
    }
    if (!agents.some((t) => t.agent === routed)) {
      const next = agents[agents.length - 1].agent;
      this.composer._mentionAgent = next;
      this.composer.setSpecialist(next);
      this.hooks.switchAgent?.(next);
    }
  }

  removeToken(index) {
    const input = this.composer.input;
    const tokens = parseMentionTokens(input.value);
    const tok = tokens[index];
    if (!tok) {
      return;
    }
    let end = tok.end;
    if (input.value[end] === ' ') {
      end += 1;
    }
    const next = input.value.slice(0, tok.start) + input.value.slice(end);
    this.composer.setInputValue(next);
    input.setSelectionRange(tok.start, tok.start);
    input.focus();
  }

  renderChips() {
    if (!this.refBar) {
      return;
    }
    const tokens = parseMentionTokens(this.composer.input.value);
    const sig = tokens.map((t) => t.raw).join('\n');
    if (sig === this._chipSig) {
      return;
    }
    this._chipSig = sig;
    this.refBar.replaceChildren();
    tokens.forEach((tok, idx) => {
      const chip = this.doc.createElement('span');
      chip.className = 'att-chip ref-chip ref-' + tok.kind;
      chip.dataset.mentionId = tok.id;
      chip.title = sanitizeMentionLabel(tok.title);
      const kindLabel = this.doc.createElement('span');
      kindLabel.className = 'ref-kind';
      kindLabel.textContent =
        tok.kind === 'file' ? '文件' : tok.kind === 'thread' ? '会话' : '分身';
      const text = this.doc.createElement('span');
      text.className = 'ref-text';
      text.textContent = sanitizeMentionLabel(tok.label);
      const rm = this.doc.createElement('button');
      rm.type = 'button';
      rm.className = 'ref-rm';
      rm.textContent = '×';
      rm.title = '移除引用';
      rm.setAttribute('aria-label', '移除引用 ' + sanitizeMentionLabel(tok.label));
      rm.onmousedown = (e) => e.preventDefault();
      rm.onclick = (e) => {
        e.preventDefault();
        this.removeToken(idx);
      };
      chip.append(kindLabel, text, rm);
      this.refBar.appendChild(chip);
    });
  }

  handleKey(event) {
    if (isImeComposing(event) || this._composing) {
      return false;
    }
    this._suppressOpen = false;
    const key = event.key;
    if (this.isOpenFlag && !event.shiftKey) {
      if (key === 'ArrowDown' || key === 'ArrowUp') {
        event.preventDefault();
        event.stopPropagation?.();
        this.move(key === 'ArrowDown' ? 1 : -1);
        return true;
      }
      if ((key === 'Enter' || key === 'Tab') && this.items.length) {
        event.preventDefault();
        event.stopPropagation?.();
        this.pick(this.activeIdx);
        return true;
      }
      if (key === 'Escape') {
        event.preventDefault();
        event.stopPropagation?.();
        this._dismissed = {
          start: this.trigger?.start ?? -1,
          val: this.composer.input.value,
          caret: this.composer.input.selectionStart,
        };
        this.hide();
        return true;
      }
    }
    const input = this.composer.input;
    if (
      key === 'Backspace' &&
      !this.isOpenFlag &&
      input.selectionStart === input.selectionEnd
    ) {
      const hit = tokenBeforeCaret(input.value, input.selectionStart);
      if (hit) {
        event.preventDefault();
        event.stopPropagation?.();
        input.value =
          input.value.slice(0, hit.deleteStart) +
          input.value.slice(hit.deleteEnd);
        input.setSelectionRange(hit.deleteStart, hit.deleteStart);
        this.composer.updateChrome();
        return true;
      }
    }
    return false;
  }
}
