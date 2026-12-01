import { escapeHtml, headingSlug } from './escape.js';
import { highlightCode, isHtmlLang, normalizeLang } from './highlight.js';
import {
  SANITIZE_CONFIG,
  createDomPurifySanitizer,
  isSafeUrl,
} from './sanitize.js';
import { Marked } from './vendor/marked.esm.js';

const PREVIEW_BUTTON =
  '<button type="button" class="code-preview" data-code-preview>' +
  '[preview]</button>';
const COPY_BUTTON =
  '<button type="button" class="code-copy" data-code-copy>[copy]</button>';
const BLOCK_CACHE_LIMIT = 256;

function renderCodeToken({ text, lang }) {
  const rawLang = String(lang || '').trim().split(/\s+/)[0] || 'text';
  const norm = normalizeLang(rawLang);
  const preview = isHtmlLang(rawLang) ? PREVIEW_BUTTON : '';
  const head =
    '<div class="code-head"><span class="code-lang">$ ' +
    escapeHtml(rawLang) +
    '</span><span class="code-actions">' +
    preview +
    COPY_BUTTON +
    '</span></div>';
  const body = highlightCode(text, norm);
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
    breaks: false,
    renderer: buildRenderer({ escapeRawHtml }),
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

class BlockRenderCache {
  constructor(active, applySanitize) {
    this.active = active;
    this.applySanitize = applySanitize;
    this.cache = new Map();
  }

  parseSlice(slice, links, linkSig) {
    const key = JSON.stringify(slice.map((t) => [t.type, t.raw])) + linkSig;
    if (this.cache.has(key)) {
      const hit = this.cache.get(key);
      this.cache.delete(key);
      this.cache.set(key, hit);
      return hit;
    }
    const tokens = [...slice];
    tokens.links = links;
    const html = this.active.parser(tokens);
    const clean = this.applySanitize
      ? this.applySanitize(html, SANITIZE_CONFIG)
      : html;
    const block = { key, html: clean };
    this.cache.set(key, block);
    return block;
  }

  render(text) {
    const source = String(text ?? '');
    if (!source.trim()) {
      return [];
    }
    const tokens = this.active.lexer(source);
    const links = tokens.links || {};
    const linkSig = Object.keys(links).length ? JSON.stringify(links) : '';
    const blocks = groupBlockTokens(tokens).map((slice) => {
      return this.parseSlice(slice, links, linkSig);
    });
    while (this.cache.size > BLOCK_CACHE_LIMIT) {
      this.cache.delete(this.cache.keys().next().value);
    }
    return blocks;
  }
}

const domPurifySanitize = createDomPurifySanitizer();

export function createMarkdownRenderer({ sanitize } = {}) {
  const applySanitize = sanitize || domPurifySanitize;
  const active = createMarked(!applySanitize);
  const blockCache = new BlockRenderCache(active, applySanitize);
  const render = (text) => {
    const html = active.parse(String(text ?? ''));
    return applySanitize ? applySanitize(html, SANITIZE_CONFIG) : html;
  };
  render.blocks = (text) => blockCache.render(text);
  return render;
}

export const renderMarkdown = createMarkdownRenderer();
