import DOMPurify from './vendor/purify.es.js?v=20261204';
import { escapeHtml, headingSlug } from './escape.js';
import { extractMathSegments, hydrateMath } from './math_render.js';

export { extractMathSegments, hydrateMath };

let mermaidPromise = null;
let mermaidUid = 0;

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
