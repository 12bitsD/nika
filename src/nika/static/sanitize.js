import DOMPurify from './vendor/purify.es.js?v=20261204';

const SAFE_SCHEMES = new Set(['http', 'https', 'mailto']);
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

export function isSafeUrl(href) {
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
const UNSAFE_STYLE_RE = new RegExp(
  'position\\s*:\\s*(?:fixed|absolute)|z-index\\s*:|' +
    'var\\s*\\(|--[\\w-]+\\s*:|url\\s*\\(|image(?:-set)?\\s*\\(|' +
    'expression\\s*\\(|behavior\\s*:|-moz-binding',
  'i',
);
const SAFE_STYLE_PROPS = new Set(
  ('background background-color border border-bottom border-collapse ' +
    'border-color border-left border-radius border-right border-spacing ' +
    'border-style border-top border-width color font-size font-style ' +
    'font-weight letter-spacing line-height list-style-type margin ' +
    'margin-bottom margin-left margin-right margin-top max-width ' +
    'overflow-wrap padding padding-bottom padding-left padding-right ' +
    'padding-top text-align text-decoration text-decoration-line ' +
    'vertical-align white-space word-break').split(' '),
);
const NEGATIVE_LENGTH_RE = /(?:^|[^a-zA-Z_])-\s*\.?\d/;
const SAFE_CSS_FNS =
  'rgba?|hsla?|hwb|oklch|oklab|lab|lch|color-mix|color|' +
  '(?:linear|radial|conic)-gradient';
const UNSAFE_CSS_FN_RE = new RegExp(
  `(?<![a-z0-9_-])(?!(?:${SAFE_CSS_FNS})\\s*\\()[a-z-]+\\s*\\(`,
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

function isSafeDeclaration(decl) {
  const idx = decl.indexOf(':');
  if (idx <= 0) {
    return '';
  }
  const prop = decl.slice(0, idx).trim().toLowerCase();
  const value = decl.slice(idx + 1).trim();
  if (!SAFE_STYLE_PROPS.has(prop) || !value) {
    return '';
  }
  const badValue =
    UNSAFE_STYLE_RE.test(value) ||
    NEGATIVE_LENGTH_RE.test(value) ||
    UNSAFE_CSS_FN_RE.test(value);
  if (badValue) {
    return '';
  }
  return `${prop}: ${value}`;
}

function sanitizeInlineStyle(raw) {
  const audited = normalizeCssForAudit(raw);
  const kept = audited.split(';').map(isSafeDeclaration).filter(Boolean);
  return kept.join('; ');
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
  const clean = sanitizeInlineStyle(String(data.attrValue || ''));
  data.attrValue = clean;
  data.keepAttr = clean.length > 0;
}

export function createDomPurifySanitizer() {
  if (!DOMPurify.isSupported) {
    return null;
  }
  DOMPurify.addHook('uponSanitizeAttribute', guardAttribute);
  return (html, cfg) => DOMPurify.sanitize(html, cfg);
}
