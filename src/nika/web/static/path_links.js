import { isPreviewablePath } from './file_kinds.js';

const PATH_TOKEN_RE =
  /(?:\/(?:[\w.@+-]{1,255}\/)+[\w.@+-]{1,255}\.[A-Za-z][A-Za-z0-9]{0,9}|\.\/[\w.@+-]{1,255}\.[A-Za-z][A-Za-z0-9]{0,9}|(?:[\w.@+-]{1,255}\/)+[\w.@+-]{1,255}\.[A-Za-z][A-Za-z0-9]{0,9})(?:#L\d+(?:-L?\d+)?|:\d+(?::\d+|-\d+)?)?/g;
const EXT_RE = /^[\w.@+-]+\.[A-Za-z][A-Za-z0-9]{0,9}$/;
const DENIED_SEGMENTS = new Set([
  '.git', '.ssh', 'node_modules', '__pycache__', '.hg', '.svn',
  '.aws', '.kube', '.gnupg', '.netrc', '.npmrc', '.envrc', '.s3cfg', '.dockercfg',
]);

function isSensitiveName(seg) {
  const s = seg.toLowerCase();
  return (
    DENIED_SEGMENTS.has(s) ||
    s === '.env' ||
    s.startsWith('.env.') ||
    s.startsWith('id_') ||
    s.startsWith('credentials') ||
    s.startsWith('nika.db') ||
    s === 'secrets' ||
    s.startsWith('secrets.') ||
    s.endsWith('.pem') ||
    s.endsWith('.key') || s.endsWith('.tfvars')
  );
}

export function parseInlineCodePath(raw) {
  const text = String(raw || '').trim();
  if (!text || text.length > 300 || /[\s`<>"'\\]/.test(text)) {
    return null;
  }
  let pathPart = text;
  let line = 1;
  let endLine = 0;
  const hashMatch = text.match(/^(.*?)#L(\d+)(?:-L?(\d+))?$/i);
  const colonMatch = !hashMatch
    ? text.match(/^(.*?):(\d+)(?::(\d+)|-(\d+))?$/)
    : null;
  if (hashMatch) {
    pathPart = hashMatch[1];
    line = Number(hashMatch[2]) || 1;
    endLine = Number(hashMatch[3]) || 0;
  } else if (colonMatch) {
    pathPart = colonMatch[1];
    line = Number(colonMatch[2]) || 1;
    endLine = Number(colonMatch[3] || colonMatch[4]) || 0;
  }
  if (pathPart.includes(':') || pathPart.includes('%')) {
    return null;
  }
  const explicitDot = pathPart.startsWith('./');
  while (pathPart.startsWith('./')) {
    pathPart = pathPart.slice(2);
  }
  const isAbs = pathPart.startsWith('/') && !pathPart.startsWith('//');
  if (!pathPart || pathPart.endsWith('/') || (pathPart.startsWith('/') && !isAbs)) {
    return null;
  }
  const segs = (isAbs ? pathPart.slice(1) : pathPart).split('/');
  if (segs.length < 2 && !explicitDot) {
    return null;
  }
  for (const seg of segs) {
    if (!seg || seg === '.' || seg === '..' || isSensitiveName(seg)) {
      return null;
    }
  }
  const name = segs[segs.length - 1];
  if (!EXT_RE.test(name)) {
    return null;
  }
  if (isAbs) {
    return {
      path: name,
      target: '/' + segs.slice(0, -1).join('/'),
      line,
      endLine,
    };
  }
  return { path: segs.join('/'), line, endLine };
}

function hasBlockedAncestor(node, stopEl) {
  let cur = node;
  while (cur) {
    const tag = String(cur.tagName || '').toLowerCase();
    if (tag === 'pre' || tag === 'a' || tag === 'button') {
      return true;
    }
    if (cur.getAttribute?.('data-ws-path') != null) {
      return true;
    }
    if (cur === stopEl) {
      break;
    }
    cur = cur.parentNode;
  }
  return false;
}

function linkifyTextNode(node, doc) {
  const text = String(node.textContent ?? node.data ?? '');
  if (!text.includes('/') || text.length > 4096) {
    return;
  }
  PATH_TOKEN_RE.lastIndex = 0;
  const pieces = [];
  let cursor = 0;
  let m = PATH_TOKEN_RE.exec(text);
  while (m) {
    const token = m[0];
    const start = m.index;
    const end = start + token.length;
    const before = start > 0 ? text[start - 1] : '';
    const after = end < text.length ? text[end] : '';
    const blockedBoundary =
      /[\w.@+:/-]/.test(before) || after === '/' || after === ':';
    const parsed = blockedBoundary ? null : parseInlineCodePath(token);
    if (parsed) {
      if (start > cursor) {
        pieces.push(doc.createTextNode(text.slice(cursor, start)));
      }
      const btn = doc.createElement('button');
      btn.type = 'button';
      btn.className = 'ws-path-link';
      btn.setAttribute('data-ws-path', parsed.path);
      if (parsed.target) {
        btn.setAttribute('data-ws-target', parsed.target);
      }
      btn.setAttribute('data-ws-line', String(parsed.line));
      if (parsed.endLine) {
        btn.setAttribute('data-ws-end-line', String(parsed.endLine));
      }
      const preview = isPreviewablePath(parsed.path);
      if (preview) {
        btn.setAttribute('data-ws-preview', '1');
      }
      btn.title = (preview ? '在工作区预览打开 ' : '在侧栏打开 ') + parsed.path;
      btn.textContent = token;
      pieces.push(btn);
      cursor = end;
    }
    m = PATH_TOKEN_RE.exec(text);
  }
  if (!pieces.length) {
    return;
  }
  if (cursor < text.length) {
    pieces.push(doc.createTextNode(text.slice(cursor)));
  }
  const parent = node.parentNode;
  if (!parent) {
    return;
  }
  for (const piece of pieces) {
    parent.insertBefore(piece, node);
  }
  parent.removeChild(node);
}

export function linkifyInlineCodePaths(rootEl, doc) {
  if (
    !rootEl ||
    typeof doc?.createTreeWalker !== 'function' ||
    !globalThis.NodeFilter
  ) {
    return;
  }
  const found = rootEl.querySelectorAll?.('code') || [];
  const codes =
    String(rootEl.tagName || '').toLowerCase() === 'code'
      ? [rootEl, ...found]
      : found;
  for (const code of codes) {
    if (hasBlockedAncestor(code, rootEl)) {
      continue;
    }
    const walker = doc.createTreeWalker(code, globalThis.NodeFilter.SHOW_TEXT);
    const nodes = [];
    let cur = walker.nextNode();
    while (cur) {
      nodes.push(cur);
      cur = walker.nextNode();
    }
    for (const node of nodes) {
      if (!hasBlockedAncestor(node.parentNode, code)) {
        linkifyTextNode(node, doc);
      }
    }
  }
}

export function bindWorkspacePathLinks(
  feedEl,
  { onOpenPath, onPreviewPath } = {},
) {
  if (!feedEl?.addEventListener) {
    return;
  }
  feedEl.addEventListener('click', (ev) => {
    const btn = ev.target?.closest?.('[data-ws-path]');
    if (!btn) {
      return;
    }
    if (ev.button != null && ev.button !== 0) {
      return;
    }
    if (ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) {
      return;
    }
    const path = btn.getAttribute?.('data-ws-path') || btn.dataset?.wsPath;
    if (!path) {
      return;
    }
    ev.preventDefault();
    const line = Number(
      btn.getAttribute?.('data-ws-line') || btn.dataset?.wsLine || 1,
    );
    const endLine = Number(
      btn.getAttribute?.('data-ws-end-line') || btn.dataset?.wsEndLine || 0,
    );
    const expect = btn.getAttribute?.('data-ws-expect') || '';
    const anchor = btn.getAttribute?.('data-ws-anchor') || '';
    const target = btn.getAttribute?.('data-ws-target') || '';
    if (btn.getAttribute?.('data-ws-preview') === '1' && onPreviewPath) {
      const opt = anchor ? { anchor } : {};
      if (target) opt.target = target;
      onPreviewPath(path, opt);
      return;
    }
    const opt = expect ? { line, endLine, expect } : { line, endLine };
    if (target) opt.target = target;
    onOpenPath?.(path, opt);
  });
}

const HREF_NAME_RE = /^[\p{L}\p{N}_@+.-]+\.[A-Za-z][A-Za-z0-9]{0,9}$/u;
const SCHEME_PREFIX_RE = /^[a-z][a-z0-9+.-]*:/i;

export function parseWorkspaceHref(rawHref) {
  const raw = String(rawHref || '').trim();
  if (!raw || raw.length > 1024 || /[\u0000-\u001f\\<>"]/.test(raw)) {
    return null;
  }
  if (
    raw.startsWith('#') ||
    raw.startsWith('//') ||
    raw.startsWith('~') ||
    raw.includes('%') ||
    SCHEME_PREFIX_RE.test(raw)
  ) {
    return null;
  }
  const qIdx = raw.indexOf('?');
  const hIdx = raw.indexOf('#');
  const cut =
    qIdx < 0 && hIdx < 0
      ? raw.length
      : Math.min(qIdx < 0 ? raw.length : qIdx, hIdx < 0 ? raw.length : hIdx);
  let pathPart = raw.slice(0, cut);
  const frag = cut < raw.length ? raw.slice(cut) : '';
  let line = 1;
  let endLine = 0;
  let anchor = '';
  const hashLine = frag.match(/^#L(\d+)(?:-L?(\d+))?$/i);
  const colonLine = hashLine
    ? null
    : pathPart.match(/^(.*?):(\d+)(?::(\d+)|-(\d+))?$/);
  if (hashLine) {
    line = Number(hashLine[1]) || 1;
    endLine = Number(hashLine[2]) || 0;
  } else if (colonLine) {
    pathPart = colonLine[1];
    line = Number(colonLine[2]) || 1;
    endLine = Number(colonLine[3] || colonLine[4]) || 0;
  } else if (frag.startsWith('#')) {
    anchor = frag;
  }
  if (pathPart.includes(':')) {
    return null;
  }
  while (pathPart.startsWith('./')) {
    pathPart = pathPart.slice(2);
  }
  const isAbs = pathPart.startsWith('/') && !pathPart.startsWith('//');
  if (!pathPart || pathPart.endsWith('/') || (pathPart.startsWith('/') && !isAbs)) {
    return null;
  }
  const segs = (isAbs ? pathPart.slice(1) : pathPart).split('/');
  if (segs.length > 32 || (isAbs && segs.length < 2)) {
    return null;
  }
  for (const seg of segs) {
    if (
      !seg ||
      seg === '.' ||
      seg === '..' ||
      seg.length > 255 ||
      isSensitiveName(seg)
    ) {
      return null;
    }
  }
  const name = segs[segs.length - 1];
  if (!HREF_NAME_RE.test(name)) {
    return null;
  }
  const path = isAbs ? name : segs.join('/');
  const noLine = !hashLine && !colonLine;
  const out = {
    path,
    line,
    endLine,
    anchor,
    preview: noLine && isPreviewablePath(path),
  };
  if (isAbs) {
    out.target = '/' + segs.slice(0, -1).join('/');
  }
  return out;
}

export function linkifyWorkspaceAnchors(rootEl, doc) {
  if (!rootEl?.querySelectorAll) {
    return;
  }
  const anchors = Array.from(rootEl.querySelectorAll('a') || []);
  for (const a of anchors) {
    if (a.getAttribute?.('data-ws-path') != null) {
      continue;
    }
    const parsed = parseWorkspaceHref(a.getAttribute('href') || '');
    if (!parsed) {
      continue;
    }
    a.setAttribute('data-ws-path', parsed.path);
    if (parsed.target) {
      a.setAttribute('data-ws-target', parsed.target);
    }
    a.setAttribute('data-ws-line', String(parsed.line));
    if (parsed.endLine) {
      a.setAttribute('data-ws-end-line', String(parsed.endLine));
    }
    if (parsed.anchor) {
      a.setAttribute('data-ws-anchor', parsed.anchor);
    }
    if (parsed.preview) {
      a.setAttribute('data-ws-preview', '1');
    }
    if (!a.getAttribute('title')) {
      const verb = parsed.preview ? '在工作区预览打开 ' : '在侧栏打开 ';
      a.setAttribute('title', verb + (parsed.target ? parsed.target + '/' + parsed.path : parsed.path));
    }
  }
}
