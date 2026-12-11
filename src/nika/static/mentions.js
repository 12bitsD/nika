import { buildFilePaletteItems } from './palette_items.js';
import { isImeComposing } from './controls.js';
import { AGENTS } from './store.js';

const MAX_QUERY_LEN = 80;
const MAX_TOKEN_INNER = 300;
const DEBOUNCE_MS = 130;
const CACHE_TTL_MS = 5000;
const CACHE_MAX = 64;
const QUERY_RE = /^[^\s@[\]`\\]*$/u;
const PUNCT_OR_SYM = /[\s\p{P}\p{S}]/u;
const MARK_RE = /\p{M}/u;
const CJK_RE = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}]/u;
const BAD_PREV_RE = /[@`\\/._%+\-~$]/;
const BIDI_RE = /[\u202A-\u202E\u2066-\u2069]/g;
const AGENT_SET = new Set(AGENTS);

function escapeInner(value) {
  return String(value ?? '')
    .replace(/[\r\n\t]+/g, ' ')
    .replace(/\\/g, '\\\\')
    .replace(/\[/g, '\\[')
    .replace(/\]/g, '\\]');
}

export function sanitizeMentionLabel(value) {
  return String(value ?? '')
    .replace(BIDI_RE, (ch) => {
      return '\\u' + ch.charCodeAt(0).toString(16).padStart(4, '0');
    })
    .replace(/[\x00-\x1f\x7f]+/g, ' ')
    .trim();
}

function isAllowedPreceding(ch) {
  if (!ch) {
    return true;
  }
  if (PUNCT_OR_SYM.test(ch)) {
    return !BAD_PREV_RE.test(ch);
  }
  if (MARK_RE.test(ch)) {
    return false;
  }
  return CJK_RE.test(ch);
}

function charBefore(text, idx) {
  if (idx <= 0) {
    return '';
  }
  let start = idx - 1;
  const code = text.charCodeAt(start);
  if (code >= 0xdc00 && code <= 0xdfff && start > 0) {
    start -= 1;
  }
  return text.slice(start, idx);
}

const FENCE_RE = /^[ \t]{0,3}(`{3,}|~{3,})/;

function stepFence(line, fence) {
  const m = line.match(FENCE_RE);
  if (fence.ch) {
    const closes =
      m &&
      m[1][0] === fence.ch &&
      m[1].length >= fence.len &&
      !line.slice(m[0].length).trim();
    if (closes) {
      fence.ch = '';
      fence.len = 0;
    }
    return true;
  }
  if (m) {
    fence.ch = m[1][0];
    fence.len = m[1].length;
    return true;
  }
  return false;
}

function inlineRuns(line, end = line.length) {
  const runs = [];
  for (let i = 0; i < end; i++) {
    if (line[i] !== '`' || line[i - 1] === '\\') {
      continue;
    }
    let len = 1;
    while (line[i + len] === '`') {
      len += 1;
    }
    runs.push({ start: i, end: i + len, len, open: true });
    i += len - 1;
  }
  const stacks = new Map();
  const pairs = [];
  for (let r = 0; r < runs.length; r++) {
    const run = runs[r];
    const stack = stacks.get(run.len);
    if (stack && stack.length) {
      const openIdx = stack.pop();
      runs[openIdx].open = false;
      run.open = false;
      pairs.push([runs[openIdx].start, run.end]);
    } else if (stack) {
      stack.push(r);
    } else {
      stacks.set(run.len, [r]);
    }
  }
  const unpaired = runs.find((r) => r.open);
  return { pairs, firstUnpaired: unpaired ? unpaired.start : -1 };
}

function isInsideCode(text, at) {
  if (!text.includes('`') && !text.includes('~')) {
    return false;
  }
  const lineStart = text.lastIndexOf('\n', at - 1) + 1;
  const fence = { ch: '', len: 0 };
  let pos = 0;
  while (pos < lineStart) {
    const nl = text.indexOf('\n', pos);
    const end = nl === -1 ? text.length : nl;
    stepFence(text.slice(pos, end), fence);
    pos = end + 1;
  }
  if (fence.ch) {
    return true;
  }
  const cur = text.slice(lineStart, at);
  if (FENCE_RE.test(cur)) {
    return true;
  }
  return inlineRuns(cur).firstUnpaired !== -1;
}

function computeCodeMask(text) {
  if (!text.includes('`') && !text.includes('~')) {
    return null;
  }
  const n = text.length;
  const mask = new Uint8Array(n);
  const fence = { ch: '', len: 0 };
  let pos = 0;
  while (pos < n) {
    const nl = text.indexOf('\n', pos);
    const end = nl === -1 ? n : nl;
    const line = text.slice(pos, end);
    const spanEnd = nl === -1 ? n : nl + 1;
    if (stepFence(line, fence)) {
      mask.fill(1, pos, spanEnd);
    } else if (line.includes('`')) {
      const { pairs, firstUnpaired } = inlineRuns(line);
      for (const [s, e] of pairs) {
        mask.fill(1, pos + s, pos + e);
      }
      if (firstUnpaired !== -1) {
        mask.fill(1, pos + firstUnpaired, end);
      }
    }
    pos = spanEnd;
  }
  return mask;
}

export function findMentionTrigger(text, caret) {
  const val = String(text ?? '');
  if (caret <= 0 || caret > val.length) {
    return null;
  }
  if (val[0] === '/' && !/\s/.test(val.slice(0, caret))) {
    return null;
  }
  const start = val.lastIndexOf('@', caret - 1);
  if (start < 0) {
    return null;
  }
  const query = val.slice(start + 1, caret);
  if (query.length > MAX_QUERY_LEN || !QUERY_RE.test(query)) {
    return null;
  }
  if (!isAllowedPreceding(charBefore(val, start))) {
    return null;
  }
  if (isInsideCode(val, start)) {
    return null;
  }
  return { start, end: caret, query };
}

function parseBracketToken(text, start) {
  const isFile = text.startsWith('@[file:', start);
  const isThread = !isFile && text.startsWith('@[thread:', start);
  if (!isFile && !isThread) {
    return null;
  }
  const kind = isFile ? 'file' : 'thread';
  let j = start + (isFile ? 7 : 9);
  const limit = Math.min(text.length, start + MAX_TOKEN_INNER);
  let inner = '';
  let closed = false;
  while (j < limit) {
    const ch = text[j];
    if (ch === '\\') {
      const nxt = text[j + 1];
      if (nxt !== '\\' && nxt !== '[' && nxt !== ']') {
        return null;
      }
      inner += nxt;
      j += 2;
      continue;
    }
    if (ch === ']') {
      closed = true;
      break;
    }
    if (ch === '[' || ch === '\r' || ch === '\n') {
      return null;
    }
    inner += ch;
    j += 1;
  }
  if (!closed || !inner.trim()) {
    return null;
  }
  const end = j + 1;
  const raw = text.slice(start, end);
  if (isFile) {
    const ref = inner;
    const label = ref.split('/').pop() || ref;
    return { kind, id: 'file:' + ref, ref, label, title: ref, start, end, raw };
  }
  const m = inner.match(/^(\S+)\s*(?:\|\s*)?([\s\S]*)$/);
  if (!m) {
    return null;
  }
  const threadKey = m[1];
  const title = m[2].replace(/[\r\n\t]+/g, ' ').trim() || threadKey;
  return {
    kind,
    id: 'thread:' + threadKey,
    threadKey,
    label: title,
    title,
    start,
    end,
    raw,
  };
}

function isAgentAfter(text, end) {
  if (end >= text.length) {
    return true;
  }
  const next = text[end];
  if (next === '_' || next === '@' || !PUNCT_OR_SYM.test(next)) {
    return false;
  }
  return !/^\.[A-Za-z0-9]/.test(text.slice(end, end + 2));
}

export function parseMentionTokens(text) {
  const val = String(text ?? '');
  if (!val.includes('@')) {
    return [];
  }
  const codeMask = computeCodeMask(val);
  const out = [];
  let i = 0;
  while (i < val.length) {
    const at = val.indexOf('@', i);
    if (at === -1) {
      break;
    }
    if (codeMask && codeMask[at]) {
      i = at + 1;
      continue;
    }
    const bracket = parseBracketToken(val, at);
    if (bracket) {
      out.push(bracket);
      i = bracket.end;
      continue;
    }
    if (isAllowedPreceding(charBefore(val, at))) {
      const m = val.slice(at + 1, at + 24).match(/^[A-Za-z_]+/);
      if (m && AGENT_SET.has(m[0])) {
        const end = at + 1 + m[0].length;
        if (isAgentAfter(val, end)) {
          out.push({
            kind: 'agent',
            id: 'agent:' + m[0],
            agent: m[0],
            label: '@' + m[0],
            title: m[0],
            start: at,
            end,
            raw: val.slice(at, end),
          });
          i = end;
          continue;
        }
      }
    }
    i = at + 1;
  }
  return out;
}

export function formatMentionToken(item) {
  if (item.kind === 'agent') {
    const agent = item.agent || item.id;
    return '@' + agent;
  }
  if (item.kind === 'file') {
    return '@[file:' + escapeInner(item.ref) + ']';
  }
  const key = item.threadKey || item.id;
  const title = sanitizeMentionLabel(item.title || item.label || key);
  return '@[thread:' + key + ' | ' + escapeInner(title) + ']';
}

export function tokenBeforeCaret(text, caret) {
  const val = String(text ?? '');
  const tokens = parseMentionTokens(val);
  for (const token of tokens) {
    if (caret === token.end) {
      return { token, deleteStart: token.start, deleteEnd: token.end };
    }
    if (caret === token.end + 1 && val[token.end] === ' ') {
      return { token, deleteStart: token.start, deleteEnd: token.end + 1 };
    }
  }
  return null;
}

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
