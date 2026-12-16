import { escapeHtml } from './escape.js';

const KATEX_MODULE_URL = './vendor/katex.mjs?v=20261213';
const KATEX_CSS_URL = '/static/vendor/katex.min.css?v=20261213';
const MATH_TOKEN_RE = /MDMATHPLACEHOLDER(\d+)TOKEN/g;
const FENCE_RE = /^ {0,3}(`{3,}|~{3,})/;
const DOLLAR_CODE = 36;
const BACKSLASH_CODE = 92;
const SPACE_CODE = 32;

let katexLib = null;
let katexPromise = null;
const katexListeners = new Set();

export function isKatexLoaded() {
  return Boolean(katexLib);
}

export function ensureKatexCss(doc = globalThis.document) {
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

function findMathClose(src, start, closer, multiline) {
  if (multiline) {
    // A display opener immediately followed by a blank paragraph break is a
    // stray delimiter, not a formula block.
    const beforeBlank = src.slice(start).split(/\r?\n[ \t]*\r?\n/, 1)[0];
    if (!/\S/.test(beforeBlank)) {
      return -1;
    }
  }
  let j = start;
  while (j < src.length) {
    const ch = src[j];
    if (!multiline && (ch === '\n' || ch === '\r')) {
      return -1;
    }
    if (ch === '\\') {
      if (src.startsWith(closer, j)) {
        return j;
      }
      j += 2;
      continue;
    }
    if (closer === '$$' && src.startsWith('$$', j)) {
      return j;
    }
    j += 1;
  }
  return -1;
}

// Pandoc-style inline dollar rules: an opening '$' must not be followed by a
// digit or whitespace (so "$100", "$5" stay currency); the first unescaped '$'
// on the same line closes only when preceded by non-space and not followed by
// a digit. An unclosed '$' never crosses a newline to swallow later text.
function scanInlineDollar(src) {
  const first = src[1];
  if (!first || first === '$' || /[\s0-9]/.test(first)) {
    return null;
  }
  let j = 1;
  while (j < src.length) {
    const ch = src[j];
    if (ch === '\n' || ch === '\r') {
      return null;
    }
    if (ch === '\\') {
      if (src[j + 1] === '\n' || src[j + 1] === '\r') {
        return null;
      }
      j += 2;
      continue;
    }
    if (ch === '$') {
      if (src[j + 1] === '$') {
        return null;
      }
      const next = src[j + 1];
      if (j > 1 && !/\s/.test(src[j - 1]) && !(next && /[0-9]/.test(next))) {
        const tex = src.slice(1, j).trim();
        if (tex) {
          return { raw: src.slice(0, j + 1), tex, display: false };
        }
      }
      return null;
    }
    j += 1;
  }
  return null;
}

function scanMathAt(src) {
  if (src.startsWith('$$')) {
    const close = findMathClose(src, 2, '$$', true);
    if (close > 2) {
      const tex = src.slice(2, close).trim();
      if (tex) {
        return { raw: src.slice(0, close + 2), tex, display: true };
      }
    }
    return null;
  }
  if (src.startsWith('\\[')) {
    const close = findMathClose(src, 2, '\\]', true);
    if (close > 2) {
      const tex = src.slice(2, close).trim();
      if (tex) {
        return { raw: src.slice(0, close + 2), tex, display: true };
      }
    }
    return null;
  }
  if (src.startsWith('\\(')) {
    const close = findMathClose(src, 2, '\\)', false);
    if (close > 2) {
      const tex = src.slice(2, close).trim();
      if (tex) {
        return { raw: src.slice(0, close + 2), tex, display: false };
      }
    }
    return null;
  }
  if (src.charCodeAt(0) === DOLLAR_CODE) {
    return scanInlineDollar(src);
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

function mathBlockTokenizer(src) {
  const c0 = src.charCodeAt(0);
  if (c0 !== DOLLAR_CODE && c0 !== BACKSLASH_CODE && c0 !== SPACE_CODE) {
    return null;
  }
  const lead = src.match(/^ {0,3}/)[0];
  const body = src.slice(lead.length);
  if (!body.startsWith('$$') && !body.startsWith('\\[')) {
    return null;
  }
  const hit = scanMathAt(body);
  if (!hit) {
    return null;
  }
  const after = body.slice(hit.raw.length);
  if (!hit.raw.includes('\n') && after && !after.startsWith('\n') && after.trim()) {
    return null;
  }
  const raw = lead + hit.raw;
  return { type: 'math', raw, tex: hit.tex, text: hit.tex, display: true };
}

function mathInlineTokenizer(src) {
  const c0 = src.charCodeAt(0);
  if (c0 !== DOLLAR_CODE && c0 !== BACKSLASH_CODE) {
    return null;
  }
  const hit = scanMathAt(src);
  if (!hit) {
    return null;
  }
  return { type: 'math', raw: hit.raw, tex: hit.tex, text: hit.tex, display: hit.display };
}

function renderMathPlaceholder(token) {
  const mode = token.display ? 'block' : 'inline';
  return '<span data-md-math="' + mode + '">' + escapeHtml(token.raw) + '</span>';
}

// Mask math spans (preserving offsets and newlines) so GFM emphasis/strike
// delimiters like '*' or '_' inside $a*b$ never pair with prose outside math.
function maskMathForEmphasis(text) {
  if (!text.includes('$') && !text.includes('\\')) {
    return text;
  }
  let out = '';
  let i = 0;
  while (i < text.length) {
    if (text[i] === '`') {
      let ticks = 1;
      while (text[i + ticks] === '`') ticks += 1;
      const fence = '`'.repeat(ticks);
      const end = text.indexOf(fence, i + ticks);
      if (end !== -1) {
        out += text.slice(i, end + ticks);
        i = end + ticks;
        continue;
      }
    }
    const hit = scanMathAt(text.slice(i));
    if (hit) {
      out += hit.raw.replace(/[^\n\r]/g, 'a');
      i += hit.raw.length;
      continue;
    }
    out += text[i];
    i += 1;
  }
  return out;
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
        start: (src) => src.indexOf('$'),
        tokenizer: mathInlineTokenizer,
        renderer: renderMathPlaceholder,
      },
    ],
    hooks: { emStrongMask: maskMathForEmphasis },
  };
}

function findOnLine(src, start, needle) {
  let j = start;
  while (j < src.length) {
    if (src[j] === '\\') {
      if (needle === '\\]' && src.startsWith('\\]', j)) {
        return j;
      }
      j += 2;
      continue;
    }
    if (src[j] === '`') {
      let ticks = 1;
      while (src[j + ticks] === '`') ticks += 1;
      const fence = '`'.repeat(ticks);
      const end = src.indexOf(fence, j + ticks);
      if (end !== -1) {
        j = end + ticks;
        continue;
      }
    }
    if (needle === '$$' && src.startsWith('$$', j)) {
      return j;
    }
    j += 1;
  }
  return -1;
}

// Incremental frontier guard: track unclosed multi-line $$...$$ / \[...\]
// outside code fences so IncrementalBlockStream never settles half a formula.
export function stepDisplayMathFence(state, line) {
  if (state.mathEnd) {
    if (state.mathAwaitContent && !line.trim()) {
      state.mathEnd = '';
      state.mathAwaitContent = false;
      return false;
    }
    if (line.trim()) {
      state.mathAwaitContent = false;
    }
    const close = findOnLine(line, 0, state.mathEnd);
    if (close !== -1) {
      const after = line.slice(close + state.mathEnd.length).trimStart();
      state.mathEnd = '';
      if (after) {
        stepDisplayMathFence(state, after);
      }
    }
    return true;
  }
  const rest = line.replace(/^ {0,3}/, '');
  const opener = rest.startsWith('$$') ? '$$' : rest.startsWith('\\[') ? '\\]' : '';
  if (!opener) {
    return false;
  }
  const close = findOnLine(rest, 2, opener);
  if (close === -1) {
    state.mathEnd = opener;
    state.mathAwaitContent = !rest.slice(2).trim();
    return true;
  }
  const after = rest.slice(close + 2).trimStart();
  if (after) {
    return stepDisplayMathFence(state, after);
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

function collectMathPlaceholders(root, out = []) {
  if (typeof root.getAttribute === 'function' && root.getAttribute('data-md-math')) {
    out.push(root);
    return out;
  }
  for (const child of Array.from(root.children || [])) {
    if (child.nodeType === 1 || child.tagName) {
      collectMathPlaceholders(child, out);
    }
  }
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
    void loadKatex(d).catch(() => {});
    return true;
  }
  ensureKatexCss(d);
  for (const el of nodes) {
    const display = el.getAttribute('data-md-math') === 'block';
    const raw = String(el.textContent ?? '');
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
      const openerLen = 2;
      const afterOpen = trimmed.slice(openerLen);
      const closeInLine = findMathClose(afterOpen, 0, closer, false);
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
        const closeAt = findMathClose(lines[endIdx], 0, closer, false);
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
      const hit = scanMathAt(line.slice(i));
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
