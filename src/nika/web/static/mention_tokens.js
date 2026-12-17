// Pure '@' mention lexer shared by composer autocomplete and sent-message chips.
// Leaf module: depends only on static constants in store.js (no DOM / composer).

import { AGENTS } from './store.js';

const MAX_QUERY_LEN = 80;
const MAX_TOKEN_INNER = 300;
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

function isEscapedAt(text, at) {
  let bs = 0;
  let k = at - 1;
  while (k >= 0 && text[k] === '\\') {
    bs += 1;
    k -= 1;
  }
  return bs % 2 === 1;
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
    if ((codeMask && codeMask[at]) || isEscapedAt(val, at)) {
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
