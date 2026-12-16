import DOMPurify from './vendor/purify.es.js?v=20261204';
import { escapeHtml, headingSlug } from './escape.js';

const KATEX_MODULE_URL = './vendor/katex.mjs?v=20261213';
const KATEX_CSS_URL = '/static/vendor/katex.min.css?v=20261213';
const MERMAID_MODULE_URL = './vendor/mermaid.min.js?v=20261213';
const MATH_TOKEN_RE = /MDMATHPLACEHOLDER(\d+)TOKEN/g;
const FENCE_RE = /^ {0,3}(`{3,}|~{3,})/;

let katexPromise = null;
let mermaidPromise = null;
let mermaidUid = 0;

function ensureKatexCss(doc) {
  const head = doc?.head || doc?.querySelector?.('head');
  if (!head?.appendChild) {
    return;
  }
  const existing = doc.querySelector?.('link[data-md-katex-css]');
  if (existing) {
    return;
  }
  const link = doc.createElement('link');
  link.rel = 'stylesheet';
  link.href = KATEX_CSS_URL;
  link.setAttribute('data-md-katex-css', '');
  head.appendChild(link);
}

function loadKaTeX(doc = globalThis.document) {
  if (!katexPromise) {
    katexPromise = import(KATEX_MODULE_URL)
      .then((mod) => {
        ensureKatexCss(doc);
        return mod.default || mod;
      })
      .catch((err) => {
        katexPromise = null;
        throw err;
      });
  }
  return katexPromise;
}

function initOfflineMermaid(m) {
  m.initialize({
    startOnLoad: false,
    securityLevel: 'strict',
    // Render node and edge labels as native SVG <text>/<tspan> instead of
    // <foreignObject> HTML so labels survive strict SVG sanitization.
    htmlLabels: false,
    flowchart: { htmlLabels: false },
    suppressErrorRendering: true,
    theme: 'neutral',
  });
  return m;
}

function loadMermaid(doc = globalThis.document) {
  if (globalThis.mermaid && typeof globalThis.mermaid.render === 'function') {
    return Promise.resolve(initOfflineMermaid(globalThis.mermaid));
  }
  if (!mermaidPromise) {
    mermaidPromise = new Promise((resolve, reject) => {
      if (!doc?.createElement || typeof globalThis.DOMParser !== 'function') {
        reject(new Error('当前环境不支持离线 Mermaid 渲染（需要浏览器 DOM）'));
        return;
      }
      // Mermaid's official single-file bundle assigns globalThis.mermaid via a
      // classic script wrapper; load it from local /static/vendor only.
      const script = doc.createElement('script');
      script.src = '/static/vendor/mermaid.min.js?v=20261213';
      script.async = true;
      script.setAttribute('data-md-mermaid', '');
      const cleanup = () => {
        mermaidPromise = null;
      };
      script.onload = () => {
        const m = globalThis.mermaid;
        if (!m || typeof m.render !== 'function') {
          cleanup();
          reject(new Error('Mermaid bundle unavailable'));
          return;
        }
        resolve(initOfflineMermaid(m));
      };
      script.onerror = () => {
        cleanup();
        reject(new Error('本地 Mermaid 组件加载失败'));
      };
      (doc.head || doc.body || doc.documentElement)?.appendChild(script);
    });
  }
  return mermaidPromise;
}

function isCurrencyDollar(next) {
  return !next || /\s|\d/.test(next);
}

function scanLineForMath(line, out, masked) {
  let i = 0;
  while (i < line.length) {
    if (line[i] === '\\') {
      masked.push(line.slice(i, i + 2));
      i += 2;
      continue;
    }
    if (line[i] === '`') {
      let ticks = 1;
      while (line[i + ticks] === '`') ticks += 1;
      const fence = '`'.repeat(ticks);
      const end = line.indexOf(fence, i + ticks);
      if (end !== -1) {
        masked.push(line.slice(i, end + ticks));
        i = end + ticks;
        continue;
      }
      masked.push(line[i]);
      i += 1;
      continue;
    }
    if (line[i] === '$' && line[i + 1] === '$') {
      const close = line.indexOf('$$', i + 2);
      if (close > i + 2) {
        const tex = line.slice(i + 2, close).trim();
        const raw = line.slice(i, close + 2);
        const idx = out.push({ tex, display: true, raw }) - 1;
        masked.push('MDMATHPLACEHOLDER' + String(idx) + 'TOKEN');
        i = close + 2;
        continue;
      }
    }
    if (line[i] === '$' && line[i + 1] !== '$' && !isCurrencyDollar(line[i + 1])) {
      let j = i + 1;
      let close = -1;
      while (j < line.length) {
        if (line[j] === '\\') {
          j += 2;
          continue;
        }
        if (line[j] === '`') break;
        if (line[j] === '$') {
          if (j > i + 1 && !/\s/.test(line[j - 1])) {
            close = j;
          }
          break;
        }
        j += 1;
      }
      if (close !== -1) {
        const tex = line.slice(i + 1, close).trim();
        const raw = line.slice(i, close + 1);
        const idx = out.push({ tex, display: false, raw }) - 1;
        masked.push('MDMATHPLACEHOLDER' + String(idx) + 'TOKEN');
        i = close + 1;
        continue;
      }
    }
    masked.push(line[i]);
    i += 1;
  }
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
    if (!fence && line.trim().startsWith('$$')) {
      const startTrim = line.trim();
      const afterOpen = startTrim.slice(2);
      const closeInLine = afterOpen.indexOf('$$');
      if (closeInLine !== -1 && afterOpen.slice(0, closeInLine).trim()) {
        const tex = afterOpen.slice(0, closeInLine).trim();
        const raw = line;
        const id = items.push({ tex, display: true, raw }) - 1;
        outLines.push('MDMATHPLACEHOLDER' + String(id) + 'TOKEN');
        continue;
      }
      const body = [];
      let endIdx = idx + 1;
      let closed = false;
      while (endIdx < lines.length) {
        if (lines[endIdx].trim().endsWith('$$')) {
          const tail = lines[endIdx].trim().slice(0, -2);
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
    const masked = [];
    scanLineForMath(line, items, masked);
    outLines.push(masked.join(''));
  }
  return { masked: outLines.join('\n'), items };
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

export async function hydrateMath(container, items, { katex, isCurrent = () => true, doc } = {}) {
  if (!items?.length || !container) {
    return;
  }
  const d = doc || container.ownerDocument || globalThis.document;
  let lib = katex || null;
  let loadError = '';
  if (!lib) {
    try {
      lib = await loadKaTeX(d);
    } catch {
      loadError = '本地公式渲染组件不可用';
    }
  }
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
      } else if (loadError || !lib) {
        frag.appendChild(mathErrorNode(d, loadError || '公式组件缺失', item.raw, '已显示原始公式'));
      } else {
        try {
          const span = d.createElement('span');
          span.className = item.display ? 'md-math md-math-display' : 'md-math';
          span.innerHTML = lib.renderToString(item.tex, {
            displayMode: Boolean(item.display),
            throwOnError: true,
            strict: 'ignore',
            trust: false,
            output: 'htmlAndMathml',
          });
          frag.appendChild(span);
        } catch (err) {
          frag.appendChild(mathErrorNode(d, '公式语法错误', item.raw, String(err?.message || err || '')));
        }
      }
      last = MATH_TOKEN_RE.lastIndex;
    }
    if (last < text.length) {
      frag.appendChild(d.createTextNode(text.slice(last)));
    }
    textNode.parentNode?.replaceChild?.(frag, textNode);
  }
}

export function sanitizeMermaidSvg(svg) {
  if (DOMPurify?.sanitize && DOMPurify.isSupported !== false) {
    return DOMPurify.sanitize(String(svg || ''), {
      USE_PROFILES: { svg: true, svgFilters: true },
      FORBID_TAGS: [
        'script', 'foreignObject', 'iframe', 'object', 'embed', 'form', 'meta', 'link', 'base',
      ],
    });
  }
  // No sanitizer available: refuse to inject raw SVG markup.
  return '';
}

export async function renderMermaidDiagram(host, source, { mermaid, doc, isCurrent = () => true } = {}) {
  const d = doc || host?.ownerDocument || globalThis.document;
  if (!host || !d) {
    return;
  }
  const text = String(source ?? '').trim();
  if (!text) {
    return;
  }
  host.replaceChildren();
  const loading = d.createElement('div');
  loading.className = 'md-mermaid-status muted';
  loading.textContent = '正在渲染 Mermaid 图表…';
  host.appendChild(loading);
  let lib = mermaid || null;
  let errorMsg = '';
  if (!lib) {
    try {
      lib = await loadMermaid();
    } catch {
      errorMsg = '本地 Mermaid 离线渲染组件不可用';
    }
  }
  if (!isCurrent()) {
    return;
  }
  if (!errorMsg && lib) {
    try {
      mermaidUid += 1;
      const res = await lib.render('md-mmd-' + String(mermaidUid), text);
      if (!isCurrent()) {
        return;
      }
      const clean = sanitizeMermaidSvg(res?.svg || '');
      if (!clean) {
        errorMsg = '图表输出未通过安全净化，已阻止渲染';
      } else {
        host.replaceChildren();
        const box = d.createElement('div');
        box.className = 'md-mermaid';
        box.innerHTML = clean;
        host.appendChild(box);
        return;
      }
    } catch (err) {
      // Remove any error node Mermaid may have appended to document.body.
      d.getElementById?.('dmd-mmd-' + String(mermaidUid))?.remove?.();
      d.getElementById?.('md-mmd-' + String(mermaidUid))?.remove?.();
      errorMsg = 'Mermaid 语法错误：' + String(err?.message || err || '无法解析图表');
    }
  }
  host.replaceChildren();
  const errBox = d.createElement('div');
  errBox.className = 'md-mermaid-error';
  errBox.setAttribute('role', 'note');
  const head = d.createElement('div');
  head.className = 'md-mermaid-error-head';
  head.textContent = errorMsg + '（已显示原始图表源码）';
  const pre = d.createElement('pre');
  const code = d.createElement('code');
  code.textContent = text;
  pre.appendChild(code);
  errBox.append(head, pre);
  host.appendChild(errBox);
}

export async function hydrateMermaidBlocks(container, opts = {}) {
  if (!container) {
    return;
  }
  const d = opts.doc || container.ownerDocument || globalThis.document;
  const blocks = [];
  const walk = (el) => {
    const cls = String(el.className || '');
    if (cls.split(/\s+/).includes('code-block')) {
      const kids = Array.from(el.children || []);
      let lang = '';
      let codeText = '';
      const findCode = (n) => {
        if (String(n.className || '').includes('code-lang')) lang = String(n.textContent || '').trim().toLowerCase();
        if (String(n.tagName || '').toLowerCase() === 'code' && !codeText) codeText = String(n.textContent || '');
        Array.from(n.children || []).forEach(findCode);
      };
      kids.forEach(findCode);
      if (lang === 'mermaid') {
        blocks.push({ el, code: codeText });
      }
      return;
    }
    Array.from(el.children || []).forEach(walk);
  };
  Array.from(container.children || []).forEach(walk);
  await Promise.all(
    blocks.map((b) => {
      const host = d.createElement('div');
      host.className = 'md-mermaid-host';
      b.el.parentNode?.replaceChild?.(host, b.el);
      return renderMermaidDiagram(host, b.code, { ...opts, doc: d });
    }),
  );
}

function findElementById(root, id) {
  if (!root || !id) {
    return null;
  }
  const stack = Array.from(root.children || []);
  while (stack.length) {
    const el = stack.pop();
    if (el.getAttribute?.('id') === id || el.id === id) {
      return el;
    }
    if (el.children?.length) {
      stack.push(...el.children);
    }
  }
  return null;
}

export function resolveHeadingAnchor(container, href) {
  const raw = String(href || '');
  if (!raw.startsWith('#') || raw.length < 2 || !container) {
    return null;
  }
  let id = raw.slice(1);
  try {
    id = decodeURIComponent(id);
  } catch {
    // Keep the raw fragment if percent-encoding is malformed.
  }
  const candidates = id.startsWith('md-') ? [id] : [id, 'md-' + id];
  for (const cand of candidates) {
    const hit = findElementById(container, cand);
    if (hit) {
      return hit;
    }
  }
  return null;
}

export function buildHeadingToc(container, { doc } = {}) {
  const d = doc || container?.ownerDocument || globalThis.document;
  const headings = [];
  if (!container || !d) {
    return { headings, nav: null };
  }
  const used = new Set();
  const nodes = [];
  const walk = (el) => {
    const tag = String(el.tagName || '').toUpperCase();
    if (/^H[1-4]$/.test(tag)) {
      nodes.push({ el, depth: Number(tag[1]) });
    }
    Array.from(el.children || []).forEach(walk);
  };
  Array.from(container.children || []).forEach(walk);
  if (!nodes.length) {
    return { headings, nav: null };
  }
  const nav = d.createElement('nav');
  nav.className = 'ap-toc';
  nav.setAttribute('aria-label', '章节目录');
  for (const { el, depth } of nodes) {
    const text = String(el.textContent || '').trim();
    if (!text) continue;
    let id = String(el.getAttribute?.('id') || '').trim() || 'md-' + (headingSlug(text) || 'sec');
    const base = id.startsWith('md-') ? id : 'md-' + id;
    id = base;
    let n = 2;
    while (used.has(id)) {
      id = base + '-' + String(n++);
    }
    used.add(id);
    el.setAttribute('id', id);
    const btn = d.createElement('button');
    btn.type = 'button';
    btn.className = 'ap-toc-item ap-toc-d' + String(depth);
    btn.setAttribute('data-toc-target', id);
    btn.textContent = text;
    nav.appendChild(btn);
    headings.push({ id, depth, text });
  }
  return { headings, nav: headings.length ? nav : null };
}
