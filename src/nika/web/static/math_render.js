import { escapeHtml } from './escape.js';
import { Lexer } from './vendor/marked.esm.js?v=20261204';

const KATEX_MODULE_URL = new URL('./vendor/katex.mjs?v=20261213', import.meta.url).href;
const KATEX_CSS_URL = '/static/vendor/katex.min.css?v=20261213';
const MATH_TOKEN_RE = /MDMATHPLACEHOLDER(\d+)TOKEN/g;
const FENCE_RE = /^ {0,3}(`{3,}|~{3,})/;
const DOLLAR_CODE = 36;
const BACKSLASH_CODE = 92;
const SPACE_CODE = 32;
const BACKTICK_CODE = 96;
const MAX_MATH_LEN = 16384;
const MAX_DISPLAY_FENCE_LINES = 200;

let katexLib = null;
let katexPromise = null;
const katexListeners = new Set();

export function isKatexLoaded() {
  return Boolean(katexLib);
}

function ensureKatexCss(doc = globalThis.document) {
  const head = doc?.head || doc?.querySelector?.('head');
  if (!head?.appendChild) {
    return;
  }
  if (doc.querySelector?.('link[data-md-katex-css]')) {
    return;
  }
  const link = doc.createElement('link');
  link.rel = 'stylesheet';
  link.href = KATEX_CSS_URL;
  link.setAttribute('data-md-katex-css', '');
  head.appendChild(link);
}

export function loadKatex(doc = globalThis.document) {
  if (katexLib) {
    ensureKatexCss(doc);
    return katexPromise;
  }
  if (!katexPromise) {
    katexPromise = import(KATEX_MODULE_URL)
      .then((mod) => {
        katexLib = mod.default || mod;
        ensureKatexCss(doc);
        for (const fn of [...katexListeners]) {
          fn(katexLib);
        }
        return katexLib;
      })
      .catch((err) => {
        katexPromise = null;
        throw err;
      });
  }
  return katexPromise;
}

export function onKatexLoaded(fn) {
  katexListeners.add(fn);
  return () => katexListeners.delete(fn);
}

const MD_LINK_DEST_RE = /\]\((?:[a-z][a-z0-9+.-]*:|\/|#|\.\.?\/)/i;

function isEscaped(src, idx) {
  let slashes = 0;
  while (idx > 0 && src.charCodeAt(idx - 1) === BACKSLASH_CODE) {
    slashes += 1;
    idx -= 1;
  }
  return slashes % 2 === 1;
}

function memoKeyFor(closer, multiline, blankLines) {
  return multiline ? closer + (blankLines ? 'B' : 'N') : closer;
}

// Locate the closing delimiter using native indexOf (SIMD) rather than a
// per-character regex loop. failMemo (scoped to one source string) records
// natural barriers (newline / blank line / EOF) where a closer is absent so
// dense unclosed openers like "\(x \(x ..." fail in O(1) instead of O(N^2).
function findBlankLineBefore(src, start, end) {
  let search = start;
  while (search < end) {
    const nlRel = src.slice(search, end).indexOf('\n');
    if (nlRel === -1) {
      return -1;
    }
    const nl = search + nlRel;
    let k = nl + 1;
    while (k < end && (src[k] === ' ' || src[k] === '\t' || src[k] === '\r')) k += 1;
    if (k < src.length && src[k] === '\n') {
      return nl;
    }
    search = k;
  }
  return -1;
}

// Memo encoding per closer+mode: a negative value ~pos marks a hard natural
// barrier (newline / blank line / EOF) at pos with no closer before it, so any
// later opener before pos fails in O(1); a non-negative pos is a soft 16KB
// cursor where the bounded indexOf scan resumes. Every indexOf is bounded by
// slice(searchFrom, maxEnd) so it never scans past the window to EOF.
function findMathClose(src, start, closer, { multiline = false, blankLines = false } = {}, failMemo = null) {
  const maxEnd = Math.min(src.length, start + MAX_MATH_LEN);
  const memoKey = failMemo ? memoKeyFor(closer, multiline, blankLines) : '';
  let searchFrom = start;
  if (failMemo) {
    const cached = failMemo.get(memoKey);
    if (cached !== undefined && start < (cached < 0 ? ~cached : cached)) {
      if (cached < 0) {
        return -1;
      }
      searchFrom = cached;
    }
  }
  while (searchFrom < maxEnd) {
    const closeRel = src.slice(searchFrom, maxEnd).indexOf(closer);
    if (closeRel === -1) {
      if (failMemo) {
        let barrier = -1;
        if (maxEnd === src.length) {
          barrier = src.length;
        } else if (!multiline) {
          const nlRel = src.slice(searchFrom, maxEnd).indexOf('\n');
          if (nlRel !== -1) barrier = searchFrom + nlRel;
        } else if (!blankLines) {
          const blankIdx = findBlankLineBefore(src, searchFrom, maxEnd);
          if (blankIdx !== -1) barrier = blankIdx;
        }
        failMemo.set(memoKey, barrier === -1 ? maxEnd : ~barrier);
      }
      return -1;
    }
    const close = searchFrom + closeRel;
    const seg = src.slice(start, close);
    if (!multiline) {
      if (seg.includes('\n') || seg.includes('\r') || seg.includes('`') || MD_LINK_DEST_RE.test(seg)) {
        return -1;
      }
    } else if (seg.includes('\n')) {
      const beforeBlank = seg.split(/\r?\n[ \t]*\r?\n/, 1)[0];
      if ((!blankLines && beforeBlank.length !== seg.length) || (blankLines && !/\S/.test(beforeBlank))) {
        return -1;
      }
    }
    if (!isEscaped(src, close)) {
      return close;
    }
    searchFrom = close + 1;
  }
  return -1;
}

// Pandoc-style inline dollar rules: an opening '$' must not be followed by
// whitespace; the first unescaped '$' on the same line closes only when
// preceded by non-space and not followed by a digit (so "$5 and $10",
// "$5, $10", "$100和$200" stay currency while "$2^n$", "$0.5$" are math).
function scanInlineDollar(src, start = 0, failMemo = null) {
  const contentStart = start + 1;
  const first = src[contentStart];
  if (!first || first === '$' || /\s/.test(first)) {
    return null;
  }
  const maxEnd = Math.min(src.length, contentStart + MAX_MATH_LEN);
  let searchFrom = contentStart;
  if (failMemo) {
    const cached = failMemo.get('$');
    if (cached !== undefined && contentStart < (cached < 0 ? ~cached : cached)) {
      if (cached < 0) {
        return null;
      }
      searchFrom = cached;
    }
  }
  while (searchFrom < maxEnd) {
    const closeRel = src.slice(searchFrom, maxEnd).indexOf('$');
    if (closeRel === -1) {
      if (failMemo) {
        let barrier = -1;
        if (maxEnd === src.length) {
          barrier = src.length;
        } else {
          const nlRel = src.slice(searchFrom, maxEnd).indexOf('\n');
          if (nlRel !== -1) barrier = searchFrom + nlRel;
        }
        failMemo.set('$', barrier === -1 ? maxEnd : ~barrier);
      }
      return null;
    }
    const close = searchFrom + closeRel;
    const seg = src.slice(contentStart, close);
    if (seg.includes('\n') || seg.includes('\r') || seg.includes('`') || MD_LINK_DEST_RE.test(seg)) {
      return null;
    }
    if (isEscaped(src, close)) {
      searchFrom = close + 1;
      continue;
    }
    if (src[close + 1] === '$') {
      return null;
    }
    const next = src[close + 1];
    if (close > contentStart && !/\s/.test(src[close - 1]) && !(next && /[0-9]/.test(next))) {
      const tex = src.slice(contentStart, close).trim();
      if (tex) {
        return { raw: src.slice(start, close + 1), tex, display: false };
      }
    }
    return null;
  }
  return null;
}

function scanDisplayMath(src, start, closer, failMemo = null) {
  const contentStart = start + 2;
  // Check whether the opener sits alone on its line without scanning ahead to
  // EOF/newline; non-whitespace right after $$ / \[ answers in O(1).
  let p = contentStart;
  const wsEnd = Math.min(src.length, contentStart + 256);
  while (p < wsEnd && (src[p] === ' ' || src[p] === '\t')) p += 1;
  const c = src.charCodeAt(p);
  const close = findMathClose(
    src,
    contentStart,
    closer,
    { multiline: true, blankLines: p >= src.length || c === 10 || c === 13 },
    failMemo,
  );
  if (close > contentStart) {
    const tex = src.slice(contentStart, close).trim();
    if (tex) {
      return { raw: src.slice(start, close + 2), tex, display: true };
    }
  }
  return null;
}

function scanMathAt(src, start = 0, failMemo = null) {
  if (src.startsWith('$$', start)) {
    return scanDisplayMath(src, start, '$$', failMemo);
  }
  if (src.startsWith('\\[', start)) {
    return scanDisplayMath(src, start, '\\]', failMemo);
  }
  if (src.startsWith('\\(', start)) {
    const close = findMathClose(src, start + 2, '\\)', {}, failMemo);
    if (close > start + 2) {
      const tex = src.slice(start + 2, close).trim();
      if (tex) {
        return { raw: src.slice(start, close + 2), tex, display: false };
      }
    }
    return null;
  }
  if (src.charCodeAt(start) === DOLLAR_CODE) {
    return scanInlineDollar(src, start, failMemo);
  }
  return null;
}

function unwrapMathRaw(raw, display) {
  const pairs = display
    ? [['$$', '$$'], ['\\[', '\\]']]
    : [['$', '$'], ['\\(', '\\)']];
  for (const [open, close] of pairs) {
    if (raw.startsWith(open) && raw.endsWith(close) && raw.length >= open.length + close.length) {
      return raw.slice(open.length, raw.length - close.length).trim();
    }
  }
  return null;
}

const passMemos = new WeakMap();

// Within one Marked block/inline pass `tokens` is the same array and `src`
// only shrinks from the front, so (src.length - index) is an invariant
// coordinate for sharing negative-scan cursors across openers in that pass.
function passFailMemo(tokens, srcLen) {
  if (!tokens || typeof tokens !== 'object') {
    return null;
  }
  let entry = passMemos.get(tokens);
  if (!entry || srcLen > entry.srcLen) {
    entry = { srcLen, dist: new Map() };
    passMemos.set(tokens, entry);
    return null;
  }
  entry.srcLen = srcLen;
  return {
    get: (k) => {
      const d = entry.dist.get(k);
      return d === undefined ? undefined : srcLen - d;
    },
    set: (k, idx) => entry.dist.set(k, srcLen - idx),
  };
}

function mathBlockTokenizer(src, tokens) {
  const c0 = src.charCodeAt(0);
  if (c0 !== DOLLAR_CODE && c0 !== BACKSLASH_CODE && c0 !== SPACE_CODE) {
    return null;
  }
  const lead = src.match(/^ {0,3}/)[0];
  if (!src.startsWith('$$', lead.length) && !src.startsWith('\\[', lead.length)) {
    return null;
  }
  const hit = scanMathAt(src, lead.length, passFailMemo(tokens, src.length));
  if (!hit) {
    return null;
  }
  const after = src.slice(lead.length + hit.raw.length);
  if (!hit.raw.includes('\n') && after.split('\n', 1)[0].trim()) {
    return null;
  }
  const raw = lead + hit.raw;
  return { type: 'math', raw, tex: hit.tex, text: hit.tex, display: true };
}

function mathInlineTokenizer(src, tokens) {
  const c0 = src.charCodeAt(0);
  if (c0 !== DOLLAR_CODE && c0 !== BACKSLASH_CODE) {
    return null;
  }
  const hit = scanMathAt(src, 0, passFailMemo(tokens, src.length));
  if (!hit) {
    return null;
  }
  return { type: 'math', raw: hit.raw, tex: hit.tex, text: hit.tex, display: hit.display };
}

function renderMathPlaceholder(token) {
  const mode = token.display ? 'block' : 'inline';
  // Marked's space tokenizer appends the newline that separated a block token
  // from the following text onto the previous token's raw (`$$...$$\n`), so
  // trim before emitting: the placeholder text must end on the closer.
  const raw = String(token.raw ?? '').trim();
  return '<span data-md-math="' + mode + '">' + escapeHtml(raw) + '</span>';
}

// Full-width/CJK punctuation counts as CommonMark punctuation, so a bold run
// preceded by `）` and followed by `的` (e.g. `**最多走 k 条边（k 跳）**的最短代价`)
// is not right-flanking and stays literal. The emStrongMask copy only drives
// delimiter-run flanking — offsets stay 1:1 and token text is read from the
// original source — so punctuation touching a `*` or `~~` run is swapped for a
// neutral letter there. `_` keeps CommonMark's intraword rule, a lone `~` is
// not a strikethrough delimiter, and ASCII punctuation is left untouched.
const CJK_PUNCT = '（）【】〔〕「」『』《》〈〉，。、；：！？…—～·“”‘’＂＇｜／＼＿＆＃＠％＋－＝＜＞＊＾｀｛｝';
const CJK_PUNCT_SET = new Set(CJK_PUNCT);
const CJK_PUNCT_NEAR_DELIM_RE = new RegExp(
  '(?:\\*|~~)[' + CJK_PUNCT + ']|[' + CJK_PUNCT + '](?:\\*|~~)',
);

// `*` and `~~` runs are the only delimiters whose neighbours get neutralised;
// `step` walks away from the punctuation to collect the touching run.
function hasCjkMaskableRun(text, from, step) {
  let ch = '';
  let count = 0;
  for (let i = from; i >= 0 && i < text.length; i += step) {
    const c = text[i];
    if (c !== '*' && c !== '~') {
      break;
    }
    if (ch && ch !== c) {
      break;
    }
    ch = c;
    count += 1;
  }
  return ch === '*' ? count > 0 : ch === '~' && count >= 2;
}

function maskCjkPunctNearDelims(text) {
  if (!CJK_PUNCT_NEAR_DELIM_RE.test(text)) {
    return text;
  }
  let out = '';
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (
      CJK_PUNCT_SET.has(ch) &&
      (hasCjkMaskableRun(text, i - 1, -1) || hasCjkMaskableRun(text, i + 1, 1))
    ) {
      out += 'a';
      continue;
    }
    out += ch;
  }
  return out;
}

// Mask math spans (preserving offsets and newlines) so GFM emphasis/strike
// delimiters like '*' or '_' inside $a*b$ never pair with prose outside math.
function maskMathForEmphasis(text) {
  return maskCjkPunctNearDelims(maskMathSpans(text));
}

function maskMathSpans(text) {
  if (!text.includes('$') && !text.includes('\\')) {
    return text;
  }
  const failMemo = new Map();
  let out = '';
  let i = 0;
  while (i < text.length) {
    const code = text.charCodeAt(i);
    if (code === BACKTICK_CODE) {
      let ticks = 1;
      while (text.charCodeAt(i + ticks) === BACKTICK_CODE) ticks += 1;
      const fence = '`'.repeat(ticks);
      const end = text.indexOf(fence, i + ticks);
      if (end !== -1) {
        out += text.slice(i, end + ticks);
        i = end + ticks;
        continue;
      }
      out += text[i];
      i += 1;
      continue;
    }
    if (code !== DOLLAR_CODE && code !== BACKSLASH_CODE) {
      let next = i + 1;
      while (next < text.length) {
        const c = text.charCodeAt(next);
        if (c === DOLLAR_CODE || c === BACKSLASH_CODE || c === BACKTICK_CODE) break;
        next += 1;
      }
      out += text.slice(i, next);
      i = next;
      continue;
    }
    if (code === BACKSLASH_CODE && !text.startsWith('\\(', i) && !text.startsWith('\\[', i)) {
      out += text.slice(i, i + 2);
      i += 2;
      continue;
    }
    const hit = scanMathAt(text, i, failMemo);
    if (hit) {
      out += hit.raw.replace(/[^\n\r]/g, 'a');
      i += hit.raw.length;
      continue;
    }
    const step = code === DOLLAR_CODE ? 1 : 2;
    out += text.slice(i, i + step);
    i += step;
  }
  return out;
}

// Distance from the end of the current inline source to its last '$'.
// Marked only shrinks `src` from the front within a pass, so this distance is
// invariant and lets startInline bound its search to the last '$' instead of
// scanning the whole remaining suffix on every token.
const lexerDollarDist = new WeakMap();

function startInlineDollar(src) {
  const dist = lexerDollarDist.get(this?.lexer);
  if (dist === undefined) {
    return src.indexOf('$');
  }
  if (src.length < dist) {
    return -1;
  }
  return src.slice(0, src.length - dist + 1).indexOf('$');
}

// Only run Marked's emphasis-masking pass (#r) on paragraphs that actually
// contain emphasis delimiters alongside math; plain/link-heavy paragraphs keep
// Marked's zero-mask fast path. hooks.emStrongMask is restored in finally so
// direct Lexer instances see the default too.
class MathLexer extends Lexer {
  inlineTokens(src, tokens = []) {
    const hooks = this.options.hooks;
    const mask = hooks?.emStrongMask;
    const prevDist = lexerDollarDist.get(this);
    const lastDollar = src.lastIndexOf('$');
    lexerDollarDist.set(this, lastDollar === -1 ? Infinity : src.length - lastDollar);
    const needsMask = Boolean(
      mask &&
      (src.includes('*') || src.includes('_') || src.includes('~')) &&
      (lastDollar !== -1 ||
        src.includes('\\') ||
        CJK_PUNCT_NEAR_DELIM_RE.test(src)),
    );
    if (hooks && mask && !needsMask) {
      hooks.emStrongMask = undefined;
    }
    try {
      return super.inlineTokens(src, tokens);
    } finally {
      if (prevDist === undefined) {
        lexerDollarDist.delete(this);
      } else {
        lexerDollarDist.set(this, prevDist);
      }
      if (hooks && mask) {
        hooks.emStrongMask = mask;
      }
    }
  }
}

export function createMathLexer(options) {
  return new MathLexer(options);
}

export function mathMarkedOptions() {
  return {
    extensions: [
      {
        name: 'math',
        level: 'block',
        tokenizer: mathBlockTokenizer,
        renderer: renderMathPlaceholder,
      },
      {
        name: 'math',
        level: 'inline',
        start: startInlineDollar,
        tokenizer: mathInlineTokenizer,
        renderer: renderMathPlaceholder,
      },
    ],
    hooks: {
      emStrongMask: maskMathForEmphasis,
      provideLexer(block = true) {
        return block
          ? (src, opts) => new MathLexer(opts).lex(src)
          : (src, opts) => new MathLexer(opts).lexInline(src);
      },
    },
  };
}

// Match findMathClose's multiline closer semantics (no backtick skipping) so
// the frontier fence tracker always opens/closes on the exact same delimiters.
function findOnLine(src, start, needle) {
  let searchFrom = start;
  while (searchFrom < src.length) {
    const idx = src.indexOf(needle, searchFrom);
    if (idx === -1) {
      return -1;
    }
    if (!isEscaped(src, idx)) {
      return idx;
    }
    searchFrom = idx + 1;
  }
  return -1;
}

const FENCE_LIST_MARKER_RE = /^(?:[-*+]|\d{1,9}[.)])(?:[ \t]+|$)/;

function stripMathContainerPrefix(state, line) {
  let i = 0;
  const baseIndent = state.listIndent || 0;
  if (baseIndent > 3) {
    while (i < baseIndent && line[i] === ' ') i += 1;
  } else {
    while (i < 3 && line[i] === ' ') i += 1;
  }
  let inContainer = false;
  while (line[i] === '>') {
    inContainer = true;
    i += 1;
    if (line[i] === ' ') i += 1;
    let s = 0;
    while (s < 3 && line[i] === ' ') {
      i += 1;
      s += 1;
    }
  }
  const lm = FENCE_LIST_MARKER_RE.exec(line.slice(i));
  if (lm) {
    inContainer = true;
    i += lm[0].length;
    while (line[i] === ' ' || line[i] === '\t') i += 1;
  }
  if (!inContainer && (line[i] === ' ' || line[i] === '\t')) {
    return '';
  }
  return line.slice(i);
}

function isBlankContainerLine(line) {
  return /^[ \t>]*$/.test(line);
}

function advanceCodeTicks(state, text) {
  let i = 0;
  while (i < text.length) {
    if (text[i] === '\\') {
      i += 2;
      continue;
    }
    if (text[i] === '`') {
      let ticks = 1;
      while (text[i + ticks] === '`') ticks += 1;
      if (state.codeTicks === ticks) {
        state.codeTicks = 0;
      } else if (state.codeTicks === 0) {
        state.codeTicks = ticks;
      }
      i += ticks;
      continue;
    }
    i += 1;
  }
}

// Incremental frontier guard: track unclosed multi-line $$...$$ / \[...\]
// (including inside blockquotes and list items) so IncrementalBlockStream
// never settles half a formula. Iterative (no recursion) and bounded in line
// count so pathological input can neither overflow the stack nor wedge settling.
export function stepDisplayMathFence(state, line) {
  if (state.codeTicks && !state.mathEnd) {
    advanceCodeTicks(state, line);
    if (!line.trim()) {
      state.codeTicks = 0;
    }
    if (state.codeTicks) {
      return false;
    }
  } else if (!line.trim()) {
    state.codeTicks = 0;
  }
  let pos = 0;
  let firstPass = true;
  while (pos <= line.length) {
    if (state.mathEnd) {
      if (firstPass && isBlankContainerLine(line)) {
        if (!state.mathAllowBlank || state.mathAwaitContent) {
          state.mathEnd = '';
          return false;
        }
        state.mathLines = (state.mathLines || 0) + 1;
        if (state.mathLines > MAX_DISPLAY_FENCE_LINES) state.mathEnd = '';
        return true;
      }
      firstPass = false;
      state.mathAwaitContent = false;
      const close = findOnLine(line, pos, state.mathEnd);
      if (close === -1) {
        state.mathLines = (state.mathLines || 0) + 1;
        if (state.mathLines > MAX_DISPLAY_FENCE_LINES) state.mathEnd = '';
        return true;
      }
      pos = close + state.mathEnd.length;
      state.mathEnd = '';
      while (pos < line.length && (line[pos] === ' ' || line[pos] === '\t')) pos += 1;
      if (pos >= line.length) {
        return true;
      }
      continue;
    }
    const rest = firstPass ? stripMathContainerPrefix(state, line) : line.slice(pos);
    firstPass = false;
    if (!rest) {
      return false;
    }
    const opener = rest.startsWith('$$') ? '$$' : rest.startsWith('\\[') ? '\\]' : '';
    if (!opener) {
      if (rest.includes('`')) {
        advanceCodeTicks(state, rest);
      }
      return false;
    }
    const close = findOnLine(rest, 2, opener);
    if (close === -1) {
      const openerAlone = !rest.slice(2).trim();
      state.mathEnd = opener;
      state.mathAllowBlank = openerAlone;
      state.mathAwaitContent = openerAlone;
      state.mathLines = 0;
      return true;
    }
    pos = line.length - rest.length + close + 2;
    while (pos < line.length && (line[pos] === ' ' || line[pos] === '\t')) pos += 1;
    if (pos >= line.length) {
      return false;
    }
  }
  return false;
}

function mathErrorNode(doc, title, raw, detail) {
  const box = doc.createElement('span');
  box.className = 'md-math-error';
  box.setAttribute('role', 'note');
  const label = doc.createElement('span');
  label.textContent = title + (detail ? '（' + detail + '）' : '') + '：';
  const code = doc.createElement('code');
  code.textContent = raw;
  box.append(label, code);
  return box;
}

function renderMathItem(doc, item, lib, loadError) {
  if (loadError || !lib) {
    return mathErrorNode(
      doc,
      loadError || '公式组件缺失',
      item.raw,
      '已显示原始公式',
    );
  }
  try {
    const span = doc.createElement('span');
    span.className = item.display ? 'md-math md-math-display' : 'md-math';
    span.innerHTML = lib.renderToString(item.tex, {
      displayMode: Boolean(item.display),
      throwOnError: true,
      strict: 'ignore',
      trust: false,
      maxSize: 10,
      maxExpand: 1000,
      output: 'htmlAndMathml',
    });
    return span;
  } catch (err) {
    return mathErrorNode(
      doc,
      '公式语法错误',
      item.raw,
      String(err?.message || err || ''),
    );
  }
}

function walkMathPlaceholders(root, out) {
  for (const child of Array.from(root.children || [])) {
    if (child.nodeType !== 1 && !child.tagName) {
      continue;
    }
    if (typeof child.getAttribute === 'function' && child.getAttribute('data-md-math')) {
      out.push(child);
    } else {
      walkMathPlaceholders(child, out);
    }
  }
}

function collectMathPlaceholders(root) {
  const out = [];
  if (typeof root.getAttribute === 'function' && root.getAttribute('data-md-math')) {
    out.push(root);
  }
  if (root.nodeType === 1 && typeof root.querySelectorAll === 'function') {
    out.push(...root.querySelectorAll('[data-md-math]'));
    return out;
  }
  walkMathPlaceholders(root, out);
  return out;
}

export function hydrateMathElements(root, { doc, katex } = {}) {
  if (!root) {
    return false;
  }
  const d = doc || root.ownerDocument || globalThis.document;
  const nodes = collectMathPlaceholders(root);
  if (!nodes.length) {
    return false;
  }
  const lib = katex || katexLib;
  if (!lib) {
    void loadKatex(d)
      .then((loaded) => {
        if (root.isConnected !== false) {
          hydrateMathElements(root, { doc: d, katex: loaded });
        }
      })
      .catch(() => {});
    return true;
  }
  ensureKatexCss(d);
  for (const el of nodes) {
    const display = el.getAttribute('data-md-math') === 'block';
    const raw = String(el.textContent ?? '').trim();
    const tex = unwrapMathRaw(raw, display);
    if (tex === null) {
      el.removeAttribute?.('data-md-math');
      continue;
    }
    const rendered = renderMathItem(d, { tex, raw, display }, lib, '');
    el.parentNode?.replaceChild?.(rendered, el);
  }
  return true;
}

export function extractMathSegments(markdownText) {
  const lines = String(markdownText ?? '').split('\n');
  const items = [];
  const outLines = [];
  let fence = '';
  for (let idx = 0; idx < lines.length; idx += 1) {
    const line = lines[idx];
    const m = line.match(FENCE_RE);
    if (!fence && m) {
      fence = m[1][0];
      outLines.push(line);
      continue;
    }
    if (fence) {
      if (line.trim().startsWith(fence.repeat(3))) {
        fence = '';
      }
      outLines.push(line);
      continue;
    }
    const trimmed = line.trim();
    if (!fence && (trimmed.startsWith('$$') || trimmed.startsWith('\\['))) {
      const closer = trimmed.startsWith('$$') ? '$$' : '\\]';
      const afterOpen = trimmed.slice(2);
      const closeInLine = findMathClose(afterOpen, 0, closer);
      if (closeInLine > 0 && afterOpen.slice(0, closeInLine).trim()) {
        const tex = afterOpen.slice(0, closeInLine).trim();
        const id = items.push({ tex, display: true, raw: line }) - 1;
        outLines.push('MDMATHPLACEHOLDER' + String(id) + 'TOKEN');
        continue;
      }
      const body = [];
      let endIdx = idx + 1;
      let closed = false;
      while (endIdx < lines.length) {
        const closeAt = findMathClose(lines[endIdx], 0, closer);
        if (closeAt !== -1) {
          const tail = lines[endIdx].slice(0, closeAt).trim();
          if (tail) body.push(tail);
          closed = true;
          break;
        }
        body.push(lines[endIdx]);
        endIdx += 1;
      }
      const tex = (afterOpen ? [afterOpen, ...body] : body).join('\n').trim();
      if (closed && tex) {
        const raw = lines.slice(idx, endIdx + 1).join('\n');
        const id = items.push({ tex, display: true, raw }) - 1;
        outLines.push('MDMATHPLACEHOLDER' + String(id) + 'TOKEN');
        idx = endIdx;
        continue;
      }
    }
    let masked = '';
    let i = 0;
    while (i < line.length) {
      if (line[i] === '\\' && !line.startsWith('\\(', i) && !line.startsWith('\\[', i)) {
        masked += line.slice(i, i + 2);
        i += 2;
        continue;
      }
      if (line[i] === '`') {
        let ticks = 1;
        while (line[i + ticks] === '`') ticks += 1;
        const tickFence = '`'.repeat(ticks);
        const end = line.indexOf(tickFence, i + ticks);
        if (end !== -1) {
          masked += line.slice(i, end + ticks);
          i = end + ticks;
          continue;
        }
      }
      const hit = scanMathAt(line, i);
      if (hit && (hit.display || !hit.raw.includes('\n'))) {
        const id = items.push({ tex: hit.tex, display: hit.display, raw: hit.raw }) - 1;
        masked += 'MDMATHPLACEHOLDER' + String(id) + 'TOKEN';
        i += hit.raw.length;
        continue;
      }
      masked += line[i];
      i += 1;
    }
    outLines.push(masked);
  }
  return { masked: outLines.join('\n'), items };
}

export async function hydrateMath(container, items, { katex, isCurrent = () => true, doc } = {}) {
  if (!items?.length || !container) {
    return;
  }
  const d = doc || container.ownerDocument || globalThis.document;
  let lib = katex || katexLib;
  let loadError = '';
  if (!lib) {
    try {
      lib = await loadKatex(d);
    } catch {
      loadError = '本地公式渲染组件不可用';
    }
  }
  ensureKatexCss(d);
  if (!isCurrent()) {
    return;
  }
  const walk = (node, acc) => {
    for (const child of Array.from(node.childNodes || node.children || [])) {
      if (child.nodeType === 3) {
        if (String(child.textContent || child.nodeValue || '').includes('MDMATHPLACEHOLDER')) {
          acc.push(child);
        }
      } else if (child.nodeType === 1 || child.tagName) {
        walk(child, acc);
      }
    }
  };
  const textNodes = [];
  walk(container, textNodes);
  for (const textNode of textNodes) {
    const text = String(textNode.textContent ?? textNode.nodeValue ?? '');
    MATH_TOKEN_RE.lastIndex = 0;
    if (!MATH_TOKEN_RE.test(text)) {
      continue;
    }
    MATH_TOKEN_RE.lastIndex = 0;
    const frag = d.createDocumentFragment();
    let last = 0;
    let m;
    while ((m = MATH_TOKEN_RE.exec(text)) !== null) {
      if (m.index > last) {
        frag.appendChild(d.createTextNode(text.slice(last, m.index)));
      }
      const item = items[Number(m[1])];
      if (!item) {
        frag.appendChild(d.createTextNode(m[0]));
      } else {
        frag.appendChild(renderMathItem(d, item, lib, loadError));
      }
      last = MATH_TOKEN_RE.lastIndex;
    }
    if (last < text.length) {
      frag.appendChild(d.createTextNode(text.slice(last)));
    }
    textNode.parentNode?.replaceChild?.(frag, textNode);
  }
}
