const PATH_TOKEN_RE =
  /(?:\.\/[\w.@+-]{1,255}\.[A-Za-z][A-Za-z0-9]{0,9}|(?:[\w.@+-]{1,255}\/)+[\w.@+-]{1,255}\.[A-Za-z][A-Za-z0-9]{0,9})(?:#L\d+(?:-L?\d+)?|:\d+(?::\d+|-\d+)?)?/g;
const EXT_RE = /^[\w.@+-]+\.[A-Za-z][A-Za-z0-9]{0,9}$/;
const DENIED_SEGMENTS = new Set([
  '.git', '.ssh', '.nika', 'node_modules', '__pycache__', '.hg', '.svn',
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
  if (!pathPart || pathPart.startsWith('/') || pathPart.endsWith('/')) {
    return null;
  }
  const segs = pathPart.split('/');
  if (segs.length < 2 && !explicitDot) {
    return null;
  }
  for (const seg of segs) {
    if (!seg || seg === '.' || seg === '..' || isSensitiveName(seg)) {
      return null;
    }
  }
  if (!EXT_RE.test(segs[segs.length - 1])) {
    return null;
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
      btn.setAttribute('data-ws-line', String(parsed.line));
      if (parsed.endLine) {
        btn.setAttribute('data-ws-end-line', String(parsed.endLine));
      }
      btn.title = '在侧栏打开 ' + parsed.path;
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

export function bindWorkspacePathLinks(feedEl, { onOpenPath } = {}) {
  if (!feedEl?.addEventListener) {
    return;
  }
  feedEl.addEventListener('click', (ev) => {
    const btn = ev.target?.closest?.('[data-ws-path]');
    if (!btn) {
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
    onOpenPath?.(path, expect ? { line, endLine, expect } : { line, endLine });
  });
}
