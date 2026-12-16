import { escapeHtml, headingSlug } from './escape.js';
import {
  highlightCode,
  isHtmlLang,
  isLanguageLoaded,
  normalizeLang,
} from './highlight.js';
import {
  createMathLexer,
  mathMarkedOptions,
  stepDisplayMathFence,
} from './math_render.js';
import {
  SANITIZE_CONFIG,
  createDomPurifySanitizer,
  isSafeUrl,
} from './sanitize.js';
import { Marked } from './vendor/marked.esm.js?v=20261204';

const PREVIEW_BUTTON =
  '<button type="button" class="code-preview" data-code-preview ' +
  'aria-expanded="false" title="在沙箱中预览 HTML（脚本已禁用）">' +
  '<span>预览</span></button>';
const COPY_BUTTON =
  '<button type="button" class="code-copy" data-code-copy title="复制代码">' +
  '<span>复制</span></button>';
const BLOCK_CACHE_LIMIT = 256;

function codeShell(rawLang, norm, body) {
  const preview = isHtmlLang(rawLang) ? PREVIEW_BUTTON : '';
  const head =
    '<div class="code-head"><span class="code-lang">' +
    escapeHtml(rawLang) +
    '</span><span class="code-actions">' +
    preview +
    COPY_BUTTON +
    '</span></div>';
  return (
    '<div class="code-block" data-lang="' +
    escapeHtml(norm) +
    '"><pre>' +
    head +
    '<code>' +
    body +
    '</code></pre></div>'
  );
}

function codeLangOf({ lang }) {
  const raw = String(lang || '').trim().split(/\s+/)[0] || 'text';
  return { raw, norm: normalizeLang(raw) };
}

function renderCodeToken(token) {
  const { raw, norm } = codeLangOf(token);
  return codeShell(raw, norm, highlightCode(token.text, norm));
}

function renderDeferredCodeToken(token) {
  const { raw, norm } = codeLangOf(token);
  return codeShell(raw, norm, escapeHtml(token.text));
}

function plainTokenText(tokens) {
  let out = '';
  for (const tok of tokens || []) {
    if (tok.type === 'html') {
      continue;
    }
    out += tok.tokens ? plainTokenText(tok.tokens) : String(tok.text || '');
  }
  return out;
}

function buildRenderer({ escapeRawHtml }) {
  return {
    code: renderCodeToken,
    heading({ tokens, depth }) {
      const inner = this.parser.parseInline(tokens);
      const slug = headingSlug(plainTokenText(tokens));
      const idAttr = slug ? ' id="md-' + escapeHtml(slug) + '"' : '';
      return '<h' + depth + idAttr + '>' + inner + '</h' + depth + '>\n';
    },
    html({ text }) {
      return escapeRawHtml ? escapeHtml(text) : text;
    },
    link({ href, title, tokens }) {
      const label = this.parser.parseInline(tokens);
      if (!isSafeUrl(href)) {
        return label;
      }
      const safeHref = escapeHtml(String(href).trim());
      const titleAttr = title ? ' title="' + escapeHtml(title) + '"' : '';
      const external = /^https?:\/\//i.test(safeHref);
      const rel = external ? ' target="_blank" rel="noopener noreferrer"' : '';
      return (
        '<a href="' + safeHref + '"' + titleAttr + rel + '>' + label + '</a>'
      );
    },
  };
}

function createMarked(escapeRawHtml) {
  return new Marked({
    gfm: true,
    breaks: true,
    renderer: buildRenderer({ escapeRawHtml }),
    ...mathMarkedOptions(),
  });
}

const NON_CONTAINER_TAGS = new Set([
  'br', 'caption', 'col', 'colgroup', 'dd', 'dt', 'hr', 'img', 'input',
  'li', 'p', 'tbody', 'td', 'tfoot', 'th', 'thead', 'tr',
]);
const CONTAINER_TAGS = new Set(
  SANITIZE_CONFIG.ALLOWED_TAGS.filter((t) => !NON_CONTAINER_TAGS.has(t)),
);
const HTML_COMMENT_RE = /<!--[\s\S]*?(?:-->|$)/g;
const RAW_TEXT_BLOCK_RE =
  /<(pre|code|kbd|script|style|textarea)\b[^>]*>[\s\S]*?<\/\1\s*>/gi;
const HTML_TAG_RE =
  /<(\/?)([a-z][a-z0-9]*)\b(?:[^>"']|"[^"]*"|'[^']*')*>/gi;

function htmlDepthDelta(raw) {
  let delta = 0;
  const clean = raw
    .replace(HTML_COMMENT_RE, '')
    .replace(RAW_TEXT_BLOCK_RE, '');
  for (const [full, closing, name] of clean.matchAll(HTML_TAG_RE)) {
    const tag = name.toLowerCase();
    if (!CONTAINER_TAGS.has(tag) || full.endsWith('/>')) {
      continue;
    }
    delta += closing ? -1 : 1;
  }
  return delta;
}

function groupBlockTokens(tokens) {
  const groups = [];
  let current = [];
  let depth = 0;
  for (const token of tokens) {
    if (token.type === 'space' && depth === 0) {
      continue;
    }
    current.push(token);
    if (token.type === 'html') {
      depth = Math.max(0, depth + htmlDepthDelta(token.raw));
    }
    if (depth === 0) {
      groups.push(current);
      current = [];
    }
  }
  if (current.length) {
    groups.push(current);
  }
  return groups;
}

const FENCE_OPEN_RE = /^(`{3,}|~{3,})(.*)$/;
const LIST_MARKER_RE = /^(?:[-*+]|\d{1,9}[.)])[ \t]+/;
const RAW_HTML_OPEN_RE = /^<(script|style|textarea|pre)\b/i;

function rawHtmlTerminator(rest) {
  const lower = rest.toLowerCase();
  if (rest.startsWith('<!--')) {
    return rest.includes('-->') ? '' : '-->';
  }
  if (rest.startsWith('<?')) {
    return rest.includes('?>') ? '' : '?>';
  }
  if (rest.startsWith('<![CDATA[')) {
    return rest.includes(']]>') ? '' : ']]>';
  }
  const m = rest.match(RAW_HTML_OPEN_RE);
  if (!m) {
    return '';
  }
  const close = `</${m[1].toLowerCase()}>`;
  return lower.includes(close) ? '' : close;
}

function closesFence(line, state) {
  const trimmed = line.slice(0, state.fenceIndent + 3).trim();
  return (
    Boolean(trimmed) &&
    trimmed[0] === state.fence[0] &&
    trimmed.length >= state.fence.length &&
    [...trimmed].every((c) => c === state.fence[0])
  );
}

function stepTopLevelLine(state, line) {
  const lead = line.match(/^[ \t]*/)[0];
  const rest = lead.length <= 3 && !lead.includes('\t') ? line.slice(lead.length) : '';
  const isList = LIST_MARKER_RE.test(rest);
  const open = !isList && rest.match(FENCE_OPEN_RE);
  if (open && (open[1][0] !== '`' || !open[2].includes('`'))) {
    state.listActive = false;
    state.fence = open[1];
    state.fenceIndent = lead.length;
    return;
  }
  if (state.codeTicks || line.includes('$') || line.includes('\\[') || line.includes('`')) {
    stepDisplayMathFence(state, line);
    if (state.mathEnd) {
      state.listActive = false;
      return;
    }
  }
  if (lead.length > 3 || lead.includes('\t')) {
    return;
  }
  const lm = isList ? rest.match(LIST_MARKER_RE) : null;
  if (lm) {
    state.listActive = true;
    state.listIndent = lead.length + lm[0].length;
    return;
  }
  state.listActive = false;
  if (rest.trim() && lead.length < (state.listIndent || 0)) {
    state.listIndent = 0;
  }
  if (!rest.startsWith('<')) {
    return;
  }
  const end = rawHtmlTerminator(rest);
  if (end) {
    state.htmlEnd = end;
  } else {
    state.htmlDepth = Math.max(0, state.htmlDepth + htmlDepthDelta(rest));
  }
}

function stepFrontierLine(state, line) {
  if (state.fence) {
    if (closesFence(line, state)) {
      state.fence = '';
    }
  } else if (state.mathEnd) {
    stepDisplayMathFence(state, line);
  } else if (state.htmlEnd) {
    if (line.toLowerCase().includes(state.htmlEnd)) {
      state.htmlEnd = '';
    }
  } else if (state.htmlDepth > 0) {
    state.htmlDepth = Math.max(0, state.htmlDepth + htmlDepthDelta(line));
  } else {
    stepTopLevelLine(state, line);
  }
}

function confirmsCandidate(line) {
  return (
    Boolean(line.trim()) &&
    line[0] !== ' ' &&
    line[0] !== '\t' &&
    !LIST_MARKER_RE.test(line)
  );
}

function readLine(text, pos) {
  const nl = text.indexOf('\n', pos);
  const end = nl === -1 ? text.length : nl;
  const raw = text.slice(pos, end);
  return {
    line: raw.endsWith('\r') ? raw.slice(0, -1) : raw,
    nextPos: nl === -1 ? text.length : nl + 1,
  };
}

function isSettledBoundary(state) {
  return !state.fence && !state.mathEnd && !state.htmlEnd && state.htmlDepth === 0;
}

function findSafeFrontier(text, start) {
  const state = {
    fence: '', fenceIndent: 0, htmlDepth: 0, htmlEnd: '', mathEnd: '',
    codeTicks: 0, listActive: false, listIndent: 0,
  };
  let pos = start;
  let candidate = -1;
  while (pos < text.length) {
    const { line, nextPos } = readLine(text, pos);
    if (candidate !== -1 && !state.listActive && confirmsCandidate(line)) {
      return candidate;
    }
    if (!line.trim() && isSettledBoundary(state)) {
      candidate = nextPos;
      pos = nextPos;
      continue;
    }
    candidate = -1;
    stepFrontierLine(state, line);
    pos = nextPos;
  }
  return -1;
}

function pendingCodeLang(tok) {
  if (tok.type !== 'code') {
    return '';
  }
  const { raw, norm } = codeLangOf(tok);
  return norm !== 'plaintext' && !isLanguageLoaded(raw) ? norm : '';
}

function collectPendingCodeLangs(tokens, out = []) {
  for (const tok of tokens || []) {
    const lang = pendingCodeLang(tok);
    if (lang) {
      out.push(lang);
    } else if (tok.type === 'blockquote') {
      collectPendingCodeLangs(tok.tokens || [], out);
    } else if (tok.type === 'list') {
      for (const item of tok.items || []) {
        collectPendingCodeLangs(item?.tokens || [], out);
      }
    }
  }
  return out;
}

function normalizeRefLabel(label) {
  return String(label || '').replace(/\s+/g, ' ').trim().toLowerCase();
}

// Link reference labels cannot contain unescaped '[' or ']'; skip escaped
// openers so '\[notref\]' never swallows a later real '[ref]'.
const FULL_REF_RE = /(?<!\\)\[((?:\\.|[^\]\\[])*)\]\[((?:\\.|[^\]\\[])*)\]/g;
const SHORT_REF_RE = /(?<!\\)\[((?:\\.|[^\]\\[])+)\]/g;

function collectTextRefs(raw, out) {
  if (!raw || !raw.includes('[')) {
    return;
  }
  const rest = raw.replace(FULL_REF_RE, (_m, text, label) => {
    out.add(normalizeRefLabel(label || text));
    return ' ';
  });
  for (const m of rest.matchAll(SHORT_REF_RE)) {
    out.add(normalizeRefLabel(m[1]));
  }
}

function maskInlineRaw(raw, tokens) {
  if (!tokens?.length || !raw.includes('[')) {
    return raw;
  }
  let masked = raw;
  for (const sub of tokens) {
    if (
      sub.raw &&
      sub.raw.includes('[') &&
      (sub.type === 'codespan' || sub.type === 'html')
    ) {
      masked = masked.replace(sub.raw, ' '.repeat(sub.raw.length));
    }
  }
  return masked;
}

function collectSliceRefs(slice, out = new Set()) {
  for (const tok of slice) {
    if (
      !tok.raw ||
      !tok.raw.includes('[') ||
      tok.type === 'code' ||
      tok.type === 'codespan' ||
      tok.type === 'escape' ||
      tok.type === 'html' ||
      tok.type === 'math' ||
      tok.type === 'def'
    ) {
      continue;
    }
    if (tok.type === 'link' || tok.type === 'image') {
      if (
        !tok.raw.startsWith('<') &&
        !/^!?\[[\s\S]*\]\(/.test(tok.raw)
      ) {
        const full = /^!?\[[\s\S]*\]\[([\s\S]*)\]$/.exec(tok.raw);
        out.add(normalizeRefLabel(full ? full[1] || tok.text : tok.text));
      }
      continue;
    }
    if (tok.type === 'list') {
      for (const item of tok.items || []) {
        collectSliceRefs(item?.tokens || [], out);
      }
    } else if (tok.type === 'table') {
      for (const cell of tok.header || []) {
        collectSliceRefs(cell?.tokens || [], out);
      }
      for (const row of tok.rows || []) {
        for (const cell of row || []) {
          collectSliceRefs(cell?.tokens || [], out);
        }
      }
    } else if (tok.type === 'blockquote') {
      collectSliceRefs(tok.tokens || [], out);
    } else {
      // Scan the block's raw text once: unresolved shortcut/collapsed refs
      // with inline formatting or escapes (e.g. [**b**][], [`x`], [a\*b])
      // are split across sibling inline tokens by marked's lexer.
      collectTextRefs(maskInlineRaw(tok.raw, tok.tokens), out);
    }
  }
  return out;
}

function sliceLinkSig(refs, links) {
  if (!refs.size || !links) {
    return '';
  }
  let sig = '';
  for (const ref of refs) {
    if (Object.hasOwn(links, ref)) {
      const def = links[ref];
      sig +=
        '|' +
        ref +
        '=' +
        String(def?.href ?? '') +
        '\u0000' +
        String(def?.title ?? '');
    }
  }
  return sig;
}

function sliceMeta(slice, links, deferCode) {
  const pendingLangs = collectPendingCodeLangs(slice);
  const refs = collectSliceRefs(slice);
  const suffix = sliceLinkSig(refs, links) +
    (pendingLangs.length && !deferCode ? ':pending-hl' : '') +
    (deferCode ? ':defer-hl' : '');
  return {
    keyBase: JSON.stringify(slice.map((t) => [t.type, t.raw])),
    suffix,
    pendingLangs,
  };
}

const NO_LINKS = Object.freeze(Object.create(null));

function mergeLinksFirstWins(...maps) {
  const out = Object.create(null);
  for (let i = maps.length - 1; i >= 0; i--) {
    for (const [k, v] of Object.entries(maps[i] || {})) {
      out[k] = v;
    }
  }
  return out;
}

function completeTailLinks(tokens, text, streaming) {
  const all = tokens.links || NO_LINKS;
  if (!streaming || text.endsWith('\n') || !Object.keys(all).length) {
    return all;
  }
  const last = tokens[tokens.length - 1];
  if (last?.type !== 'def' || !last.raw || last.raw.endsWith('\n')) {
    return all;
  }
  const out = Object.create(null);
  for (const tok of tokens) {
    if (tok.type === 'def' && tok !== last && !(tok.tag in out)) {
      out[tok.tag] = { href: tok.href, title: tok.title };
    }
  }
  return out;
}

class IncrementalBlockStream {
  constructor(cache) {
    this.cache = cache;
    this.frontier = 0;
    this.settledRaw = '';
    this.settledEntries = [];
    this.pendingSettled = 0;
    this.resolvedLinks = Object.create(null);
    this.lastText = '';
  }

  reset() {
    this.frontier = 0;
    this.settledRaw = '';
    this.settledEntries = [];
    this.pendingSettled = 0;
    this.resolvedLinks = Object.create(null);
    this.lastText = '';
  }

  // Settled blocks parsed before a lazy highlight grammar finished loading
  // keep ':pending-hl' in their cached key/HTML. Re-parse them once the
  // grammar arrives so a later deferred sync (e.g. after Selection release)
  // does not write the stale unhighlighted block back and disarm listeners.
  refreshLoadedLangs() {
    if (!this.pendingSettled) {
      return;
    }
    for (let i = 0; i < this.settledEntries.length; i += 1) {
      const entry = this.settledEntries[i];
      const pending = entry.block.pendingLangs;
      if (!pending?.length || !pending.some((lang) => isLanguageLoaded(lang))) {
        continue;
      }
      const nextBlock = this.cache.parseSlice(entry.slice, this.resolvedLinks);
      this.settledEntries[i] = { ...entry, block: nextBlock };
      if (!nextBlock.pendingLangs?.length) {
        this.pendingSettled = Math.max(0, this.pendingSettled - 1);
      }
    }
  }

  pickNewLinks(allLinks, known) {
    const fresh = Object.create(null);
    let added = 0;
    for (const [k, v] of Object.entries(allLinks || {})) {
      if (!(k in known)) {
        fresh[k] = v;
        added += 1;
      }
    }
    return { fresh, added };
  }

  rebindSettled(fresh) {
    const freshSet = new Set(Object.keys(fresh));
    if (!freshSet.size || !this.settledEntries.length) {
      return;
    }
    this.refreshLoadedLangs();
    for (let i = 0; i < this.settledEntries.length; i += 1) {
      const entry = this.settledEntries[i];
      let hit = false;
      for (const ref of entry.refs) {
        if (freshSet.has(ref)) {
          hit = true;
          break;
        }
      }
      if (!hit) {
        continue;
      }
      const raw = entry.slice.map((t) => t.raw).join('');
      const tokens = this.cache.lex(raw, this.resolvedLinks);
      const rebound = groupBlockTokens(tokens).map((group) => {
        const block = this.cache.parseSlice(group, this.resolvedLinks);
        if (block.pendingLangs?.length) {
          this.pendingSettled += 1;
        }
        return { slice: group, refs: collectSliceRefs(group), block };
      });
      this.settledEntries.splice(i, 1, ...rebound);
      i += rebound.length - 1;
    }
  }

  advanceFrontier(text) {
    let next = findSafeFrontier(text, this.frontier);
    while (next !== -1) {
      const slice = text.slice(this.frontier, next);
      const tokens = this.cache.lex(slice, this.resolvedLinks);
      const { fresh, added } = this.pickNewLinks(
        tokens.links,
        this.resolvedLinks,
      );
      if (added > 0) {
        Object.assign(this.resolvedLinks, fresh);
        this.rebindSettled(fresh);
      }
      for (const group of groupBlockTokens(tokens)) {
        const block = this.cache.parseSlice(group, this.resolvedLinks);
        if (block.pendingLangs?.length) {
          this.pendingSettled += 1;
        }
        this.settledEntries.push({
          slice: group,
          refs: collectSliceRefs(group),
          block,
        });
      }
      this.frontier = next;
      next = findSafeFrontier(text, this.frontier);
    }
    this.settledRaw = text.slice(0, this.frontier);
  }

  resolveLinks(tailLinks, commit = false) {
    if (
      Object.keys(this.resolvedLinks).length === 0 &&
      Object.keys(tailLinks).length === 0
    ) {
      return { links: NO_LINKS };
    }
    const links = mergeLinksFirstWins(this.resolvedLinks, tailLinks);
    // Unsettled tail definitions may still grow (partial URLs, nested
    // blockquote/list defs, or multi-line titles); only commit once the
    // block crosses the safe frontier or the stream finishes.
    if (commit) {
      const { fresh, added } = this.pickNewLinks(links, this.resolvedLinks);
      if (added > 0) {
        Object.assign(this.resolvedLinks, fresh);
        this.rebindSettled(fresh);
      }
    }
    return { links };
  }

  update(rawText, prepareTail = (s) => s, streaming = false) {
    const text = String(rawText ?? '');
    if (!text.startsWith(this.lastText.slice(0, this.frontier))) {
      this.reset();
    }
    this.lastText = text;
    if (!text.trim()) {
      return [];
    }
    this.advanceFrontier(text);
    this.refreshLoadedLangs();
    const rawTail = text.slice(this.frontier);
    const tail = prepareTail(rawTail);
    const autoClosed = tail !== rawTail;
    const tailTokens = this.cache.lex(tail, this.resolvedLinks);
    const tailLinks = completeTailLinks(tailTokens, tail, streaming);
    const resolved = this.resolveLinks(tailLinks, !streaming);
    const groups = groupBlockTokens(tailTokens);
    const tailBlocks = groups.map((slice, idx) => {
      const isOpenCode =
        autoClosed && idx === groups.length - 1 && slice[0]?.type === 'code';
      return this.cache.parseSlice(slice, resolved.links, {
        deferCode: isOpenCode,
      });
    });
    return [...this.settledEntries.map((e) => e.block), ...tailBlocks];
  }
}

class BlockRenderCache {
  constructor(active, applySanitize, onLex) {
    this.active = active;
    this.applySanitize = applySanitize;
    this.onLex = onLex;
    this.cache = new Map();
  }

  lex(source, knownLinks) {
    if (this.onLex) {
      this.onLex(source.length);
    }
    if (!knownLinks || Object.keys(knownLinks).length === 0) {
      return this.active.lexer(source);
    }
    const lexer = createMathLexer(this.active.defaults);
    Object.assign(lexer.tokens.links, knownLinks);
    return lexer.lex(source);
  }

  parseSlice(slice, links, { deferCode = false } = {}) {
    const meta = sliceMeta(slice, links, deferCode);
    const key = meta.keyBase + meta.suffix;
    if (this.cache.has(key)) {
      const hit = this.cache.get(key);
      this.cache.delete(key);
      this.cache.set(key, hit);
      return hit;
    }
    const tokens = [...slice];
    tokens.links = links;
    const singleDeferred =
      deferCode && tokens.length === 1 && tokens[0].type === 'code';
    const html = singleDeferred
      ? renderDeferredCodeToken(tokens[0])
      : this.active.parser(tokens);
    const clean = this.applySanitize
      ? this.applySanitize(html, SANITIZE_CONFIG)
      : html;
    const block = {
      key,
      html: clean,
      pendingLangs: meta.pendingLangs,
    };
    if (!meta.suffix.includes(':pending-hl') && !deferCode) {
      this.cache.set(key, block);
      while (this.cache.size > BLOCK_CACHE_LIMIT) {
        this.cache.delete(this.cache.keys().next().value);
      }
    }
    return block;
  }

  render(text) {
    const source = String(text ?? '');
    if (!source.trim()) {
      return [];
    }
    const tokens = this.lex(source);
    const links = tokens.links || {};
    return groupBlockTokens(tokens).map((slice) => {
      return this.parseSlice(slice, links);
    });
  }

  createStream() {
    return new IncrementalBlockStream(this);
  }
}

const domPurifySanitize = createDomPurifySanitizer();

export function createMarkdownRenderer({ sanitize, onLex } = {}) {
  const applySanitize = sanitize || domPurifySanitize;
  const active = createMarked(!applySanitize);
  const blockCache = new BlockRenderCache(active, applySanitize, onLex);
  const render = (text) => {
    const html = active.parse(String(text ?? ''));
    return applySanitize ? applySanitize(html, SANITIZE_CONFIG) : html;
  };
  render.blocks = (text) => blockCache.render(text);
  render.createStream = () => blockCache.createStream();
  return render;
}

export const renderMarkdown = createMarkdownRenderer();
