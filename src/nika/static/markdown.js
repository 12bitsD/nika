import { escapeHtml, headingSlug } from './escape.js';
import { highlightCode, isHtmlLang, normalizeLang } from './highlight.js';
import { Marked } from './vendor/marked.esm.js';
import DOMPurify from './vendor/purify.es.js';

const SAFE_SCHEMES = new Set(['http', 'https', 'mailto']);
const PREVIEW_BUTTON =
  '<button type="button" class="code-preview" data-code-preview>' +
  '[preview]</button>';
const COPY_BUTTON =
  '<button type="button" class="code-copy" data-code-copy>[copy]</button>';
export const SANITIZE_CONFIG = Object.freeze({
  ALLOWED_TAGS: [
    'a', 'abbr', 'b', 'blockquote', 'br', 'button', 'caption', 'code',
    'col', 'colgroup', 'dd', 'del', 'details', 'div', 'dl', 'dt', 'em',
    'figcaption', 'figure', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'hr',
    'i', 'img', 'input', 'ins', 'kbd', 'li', 'mark', 'ol', 'p', 'pre',
    's', 'small', 'span', 'strong', 'sub', 'summary', 'sup', 'table',
    'tbody', 'td', 'tfoot', 'th', 'thead', 'time', 'tr', 'ul',
  ],
  ALLOWED_ATTR: [
    'align', 'alt', 'checked', 'class', 'colspan', 'data-code-copy',
    'data-code-preview', 'data-lang', 'datetime', 'disabled', 'height',
    'href', 'id', 'open', 'rel', 'reversed', 'rowspan', 'span', 'src',
    'start', 'style', 'target', 'title', 'type', 'width',
  ],
  ALLOW_DATA_ATTR: true,
  FORBID_TAGS: [
    'base', 'embed', 'form', 'iframe', 'link', 'meta', 'object', 'script',
  ],
});

function isSafeUrl(href) {
  const value = String(href || '').trim();
  if (!value || /[\u0000-\u001f]/.test(value)) {
    return false;
  }
  const scheme = value.match(/^([a-z][a-z0-9+.-]*):/i);
  if (!scheme) {
    return true;
  }
  return SAFE_SCHEMES.has(scheme[1].toLowerCase());
}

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

const SAFE_CLASS_RE =
  /^(?:hljs(?:-[\w-]+)?|code-(?:head|lang|actions|copy|preview|block))$/;
const CSS_COMMENT_RE = /\/\*[\s\S]*?(?:\*\/|$)/g;
const CSS_TOKEN_RE = new RegExp(
  '"(?:\\\\[\\s\\S]|[^"\\\\\\n\\r\\f])*"?' +
    "|'(?:\\\\[\\s\\S]|[^'\\\\\\n\\r\\f])*'?" +
    '|/\\*[\\s\\S]*?(?:\\*/|$)' +
    '|\\\\(?:[0-9a-fA-F]{1,6}\\s?|[\\s\\S])',
  'g',
);
const BLOCK_CACHE_LIMIT = 256;
const UNSAFE_STYLE_RE = new RegExp(
  'position\\s*:\\s*(?:fixed|absolute)|z-index\\s*:|' +
    'var\\s*\\(|--[\\w-]+\\s*:|url\\s*\\(|image(?:-set)?\\s*\\(|' +
    'expression\\s*\\(|behavior\\s*:|-moz-binding',
  'i',
);

function decodeCssCodePoint(hex) {
  const cp = parseInt(hex, 16);
  const bad = cp === 0 || cp > 0x10ffff || (cp >= 0xd800 && cp <= 0xdfff);
  return bad ? '\ufffd' : String.fromCodePoint(cp);
}

function decodeCssEscapes(value) {
  return value.replace(/\\([0-9a-fA-F]{1,6}\s?|[\s\S])/g, (_, esc) => {
    const hex = esc.trim();
    if (/^[0-9a-fA-F]{1,6}$/.test(hex)) {
      return decodeCssCodePoint(hex);
    }
    return esc;
  });
}

function normalizeCssForAudit(raw) {
  const css = String(raw).replace(/\r\n?|\f/g, '\n');
  const scanned = css.replace(CSS_TOKEN_RE, (tok) => {
    if (tok[0] === '"' || tok[0] === "'") {
      return '""';
    }
    if (tok.startsWith('/*')) {
      return '';
    }
    return decodeCssEscapes(tok);
  });
  return scanned
    .split(';')
    .map((part) => part.replace(CSS_COMMENT_RE, ''))
    .join(';');
}

export function guardAttribute(_node, data) {
  if (data.attrName === 'id') {
    if (!String(data.attrValue || '').startsWith('md-')) {
      data.keepAttr = false;
    }
    return;
  }
  if (data.attrName === 'class') {
    const classes = String(data.attrValue || '').trim().split(/\s+/);
    const kept = classes.filter((cls) => SAFE_CLASS_RE.test(cls));
    data.attrValue = kept.join(' ');
    data.keepAttr = kept.length > 0;
    return;
  }
  if (data.attrName !== 'style') {
    return;
  }
  const decoded = normalizeCssForAudit(String(data.attrValue || ''));
  if (UNSAFE_STYLE_RE.test(decoded)) {
    data.keepAttr = false;
  }
}

function createDomPurifySanitizer() {
  if (!DOMPurify.isSupported) {
    return null;
  }
  DOMPurify.addHook('uponSanitizeAttribute', guardAttribute);
  return (html, cfg) => DOMPurify.sanitize(html, cfg);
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
