// Rich rendering for sent-message '@' reference chips and chat Markdown images.
// Leaf-level module: no imports from composer, turns, or app (zero cycles).

import { extOf, isImagePath, isPreviewablePath } from './file_kinds.js';
import {
  parseMentionTokens,
  sanitizeMentionLabel,
} from './mention_tokens.js';
import { parseWorkspaceHref } from './path_links.js';

const ATTACHMENT_SRC_RE = /^\/api\/attachments\/([A-Za-z0-9_-]{1,128})$/;
const WORKSPACE_RAW_RE = /^\/api\/threads\/([^/?#]+)\/workspace\/raw\?(.+)$/;
const SCHEME_RE = /^[a-zA-Z][a-zA-Z0-9+.-]*:/;
const HTTP_RE = /^https?:\/\//i;
const CTRL_STRIP_RE = /[\u0000-\u001f\u007f]+/g;
const CTRL_TEST_RE = /[\u0000-\u001f\u007f]/;
const IMAGE_MIME_BY_EXT = Object.freeze({
  '.png': 'image/png',
  '.jpg': 'image/jpeg',
  '.jpeg': 'image/jpeg',
  '.gif': 'image/gif',
  '.webp': 'image/webp',
});

function inferImageMime(name) {
  return IMAGE_MIME_BY_EXT[extOf(name)] || '';
}

function blockedImage() {
  return { kind: 'blocked', src: '' };
}

export function resolveChatImageSource(
  rawSrc,
  { threadKey = '', workspaceTarget = '' } = {},
) {
  const raw = String(rawSrc || '').trim();
  if (!raw || raw.length > 2048) {
    return blockedImage();
  }
  const compact = raw.replace(CTRL_STRIP_RE, '');
  if (SCHEME_RE.test(compact) && !HTTP_RE.test(compact)) {
    return blockedImage();
  }
  const att = raw.match(ATTACHMENT_SRC_RE);
  if (att) {
    return { kind: 'attachment', src: '/api/attachments/' + att[1] };
  }
  const rawApi = raw.match(WORKSPACE_RAW_RE);
  if (rawApi) {
    const qs = new URLSearchParams(rawApi[2]);
    const rel = qs.get('path') || '';
    const target = qs.get('target') || '';
    const parsed = parseWorkspaceHref(rel);
    if (!parsed || parsed.path !== rel || !isImagePath(rel)) {
      return blockedImage();
    }
    if (target && (target.includes('..') || CTRL_TEST_RE.test(target))) {
      return blockedImage();
    }
    return { kind: 'workspace', src: raw, path: rel, target };
  }
  if (HTTP_RE.test(compact) || raw.startsWith('//')) {
    const extUrl = raw.startsWith('//') ? 'https:' + raw : compact;
    try {
      const u = new URL(extUrl);
      if ((u.protocol !== 'http:' && u.protocol !== 'https:') || !u.hostname) {
        return blockedImage();
      }
      return { kind: 'external', src: u.href, host: u.hostname };
    } catch {
      return blockedImage();
    }
  }
  const parsed = parseWorkspaceHref(raw);
  const tk = String(threadKey || '').trim();
  if (!parsed || !parsed.path || !isImagePath(parsed.path) || !tk) {
    return blockedImage();
  }
  const target = String(parsed.target || workspaceTarget || '').trim();
  const qs = new URLSearchParams({ path: parsed.path });
  if (target) {
    qs.set('target', target);
  }
  return {
    kind: 'workspace',
    src: '/api/threads/' + encodeURIComponent(tk) + '/workspace/raw?' + qs.toString(),
    path: parsed.path,
    target,
  };
}

export function createChatImageLazyLoader() {
  let io = null;
  const load = (img) => {
    const src = img?.dataset?.lazySrc || '';
    if (!src || img.getAttribute?.('src')) {
      return;
    }
    io?.unobserve?.(img);
    img.setAttribute('src', src);
  };
  const cb = (entries) => {
    for (const entry of entries || []) {
      if (entry.isIntersecting || entry.intersectionRatio > 0) {
        load(entry.target);
      }
    }
  };
  return {
    cb,
    load,
    observe(img) {
      if (!img?.dataset?.lazySrc) {
        return;
      }
      if (typeof globalThis.IntersectionObserver !== 'function') {
        load(img);
        return;
      }
      if (!io) {
        io = new globalThis.IntersectionObserver(cb, {
          rootMargin: '0px',
          threshold: 0.01,
        });
      }
      img._chatUnobserve = () => io?.unobserve?.(img);
      io.observe(img);
    },
    disconnect() {
      io?.disconnect?.();
      io = null;
    },
  };
}

function removeSrc(img) {
  if (typeof img.removeAttribute === 'function') {
    img.removeAttribute('src');
  } else if (img.attrs && 'src' in img.attrs) {
    delete img.attrs.src;
    delete img.src;
  }
}

function replaceWithNote(img, doc, cls, text) {
  const note = doc.createElement('span');
  note.className = cls;
  note.setAttribute('role', 'note');
  note.textContent = text;
  img.parentNode?.replaceChild(note, img);
  return note;
}

function wireChatImage(img, resolved, alt, opts) {
  const { onOpenAttachment, onPreviewPath, onMediaLoad } = opts;
  img.classList.add('chat-img');
  img.dataset.lazySrc = resolved.src;
  img.title = alt + ' · 点击放大预览';
  img.setAttribute('tabindex', '0');
  img.setAttribute('role', 'button');
  img.addEventListener?.('load', () => {
    img.classList.remove('chat-img-loading');
    onMediaLoad?.(img, 0);
  });
  img.addEventListener?.(
    'error',
    () => {
      img.classList.add('hidden');
      if (img.parentNode && !img._chatHelper) {
        const note = opts.doc.createElement('span');
        note.className = 'chat-img-note chat-img-error';
        note.setAttribute('role', 'note');
        note.textContent = '图片无法加载：' + alt;
        img._chatHelper = note;
        img.parentNode.insertBefore(note, img);
      }
    },
    { once: true },
  );
  const open = (ev) => {
    ev?.preventDefault?.();
    ev?.stopPropagation?.();
    if (resolved.kind === 'workspace' && resolved.path && onPreviewPath) {
      onPreviewPath(resolved.path, resolved.target ? { target: resolved.target } : {});
      return;
    }
    const name = alt || 'image';
    onOpenAttachment?.({
      url: resolved.src,
      name,
      mime: inferImageMime(resolved.path || name),
    });
  };
  img.addEventListener?.('click', open);
  img.addEventListener?.('keydown', (ev) => {
    if (ev?.key === 'Enter' || ev?.key === ' ') {
      open(ev);
    }
  });
}

function hardenChatImage(img, doc, opts) {
  if (
    img?.dataset?.chatHardened === '1' ||
    img?.getAttribute?.('data-chat-hardened') === '1'
  ) {
    return 0;
  }
  img.dataset.chatHardened = '1';
  img.setAttribute('data-chat-hardened', '1');
  const raw = String(img.getAttribute?.('src') || '').trim();
  const alt = sanitizeMentionLabel(img.getAttribute?.('alt') || '') || '图片';
  removeSrc(img);
  img.setAttribute('loading', 'lazy');
  img.setAttribute('decoding', 'async');
  img.setAttribute('referrerpolicy', 'no-referrer');
  const resolved = resolveChatImageSource(raw, opts);
  if (resolved.kind === 'blocked') {
    replaceWithNote(
      img,
      doc,
      'chat-img-note chat-img-blocked',
      '已拦截不支持的图片：' + alt,
    );
    return 0;
  }
  if (resolved.kind === 'external') {
    img.classList.add('hidden', 'chat-img');
    img.dataset.lazySrc = resolved.src;
    const btn = doc.createElement('button');
    btn.type = 'button';
    btn.className = 'chat-img-external';
    btn.textContent =
      '外部图片已拦截（' + (resolved.host || '外部链接') + '）· 点击加载';
    btn.addEventListener?.('click', (ev) => {
      ev?.preventDefault?.();
      ev?.stopPropagation?.();
      btn.remove();
      img._chatHelper = null;
      img.classList.remove('hidden');
      wireChatImage(img, resolved, alt, opts);
      if (opts.lazyLoader?.load) {
        opts.lazyLoader.load(img);
      } else {
        img.setAttribute('src', resolved.src);
      }
    });
    img._chatHelper = btn;
    img.parentNode?.insertBefore(btn, img);
    return 0;
  }
  wireChatImage(img, resolved, alt, opts);
  if (opts.observeImage) {
    opts.observeImage(img);
  } else {
    img.setAttribute('src', resolved.src);
  }
  return 1;
}

export function mountChatImages(root, doc, opts = {}) {
  if (!root?.querySelector?.('img')) {
    return 0;
  }
  const imgs = Array.from(root.querySelectorAll('img'));
  let count = 0;
  const fullOpts = { ...opts, doc };
  for (const img of imgs) {
    count += hardenChatImage(img, doc, fullOpts);
  }
  return count;
}

function buildMentionChip(tok, doc, { onSelectThread } = {}) {
  const clickable = tok.kind === 'file' || tok.kind === 'thread';
  const chip = doc.createElement(clickable ? 'button' : 'span');
  if (clickable) {
    chip.type = 'button';
  }
  chip.className = 'att-chip ref-chip ref-msg-chip ref-' + tok.kind;
  chip.dataset.mentionId = tok.id;
  chip.setAttribute('data-mention-id', tok.id);
  chip.title = sanitizeMentionLabel(tok.title);
  const kindLabel = doc.createElement('span');
  kindLabel.className = 'ref-kind';
  kindLabel.textContent =
    tok.kind === 'file' ? '文件' : tok.kind === 'thread' ? '会话' : '分身';
  const text = doc.createElement('span');
  text.className = 'ref-text';
  text.textContent = sanitizeMentionLabel(tok.label);
  chip.append(kindLabel, text);
  if (tok.kind === 'file') {
    chip.setAttribute('data-ws-path', tok.ref);
    chip.dataset.wsPath = tok.ref;
    if (isPreviewablePath(tok.ref)) {
      chip.setAttribute('data-ws-preview', '1');
      chip.dataset.wsPreview = '1';
    }
  } else if (tok.kind === 'thread') {
    chip.setAttribute('data-thread-key', tok.threadKey);
    chip.addEventListener?.('click', (ev) => {
      ev?.preventDefault?.();
      ev?.stopPropagation?.();
      onSelectThread?.(tok.threadKey);
    });
  }
  return chip;
}

export function renderUserMessageText(el, text, doc, hooks = {}) {
  const val = String(text ?? '');
  if (!val.includes('@')) {
    el.textContent = val;
    return 0;
  }
  const tokens = parseMentionTokens(val);
  if (!tokens.length) {
    el.textContent = val;
    return 0;
  }
  el.textContent = '';
  let cursor = 0;
  for (const tok of tokens) {
    if (tok.start > cursor) {
      el.appendChild(doc.createTextNode(val.slice(cursor, tok.start)));
    }
    el.appendChild(buildMentionChip(tok, doc, hooks));
    cursor = tok.end;
  }
  if (cursor < val.length) {
    el.appendChild(doc.createTextNode(val.slice(cursor)));
  }
  return tokens.length;
}
