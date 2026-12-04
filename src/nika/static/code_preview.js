import { setIconText } from './icons.js';

const FRAME_CLASS = 'code-preview-frame';
const PREVIEW_SHELL =
  '<!doctype html><html><head><meta charset="utf-8">' +
  '<meta name="color-scheme" content="light dark">' +
  '<style>body{font:14px/1.6 system-ui,sans-serif;margin:16px;' +
  'color:CanvasText;background:Canvas}</style></head><body>';

function findCodeBlock(target) {
  if (!target || typeof target.closest !== 'function') {
    return null;
  }
  const btn =
    target.closest('[data-code-preview]') ||
    target.closest('[data-code-copy]');
  if (!btn) {
    return null;
  }
  let cur = btn.parentNode;
  while (cur && !cur.getAttribute?.('data-lang')) {
    cur = cur.parentNode;
  }
  return cur ? { btn, block: cur } : null;
}

function codeTextOf(block) {
  const code = block.querySelector('code');
  return code ? code.textContent : '';
}

function buildSrcdoc(raw) {
  if (/^\s*<!doctype\s+html/i.test(raw)) {
    return raw;
  }
  return PREVIEW_SHELL + raw + '</body></html>';
}

function findFrame(block) {
  return (
    Array.from(block.children || []).find(
      (el) => el.tagName === 'IFRAME' && el.className === FRAME_CLASS,
    ) || null
  );
}

export class CodePreviewController {
  constructor(doc, root, { clipboard } = {}) {
    this.doc = doc;
    this.root = root;
    this.clipboard = clipboard || globalThis.navigator?.clipboard || null;
    this.copyTimers = new WeakMap();
    this.root.addEventListener('click', (ev) => this.onClick(ev));
  }

  setLabel(btn, iconName, label) {
    setIconText(btn, iconName, label, this.doc);
  }

  onClick(ev) {
    const found = findCodeBlock(ev.target);
    if (!found) {
      return;
    }
    if (found.btn.getAttribute('data-code-copy') !== null) {
      void this.copy(found.btn, codeTextOf(found.block));
      return;
    }
    this.togglePreview(found.btn, found.block);
  }

  fallbackCopy(text) {
    if (typeof this.doc.execCommand !== 'function') {
      return false;
    }
    const prevFocus = this.doc.activeElement;
    const area = this.doc.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    if (area.style) {
      area.style.position = 'fixed';
      area.style.opacity = '0';
    }
    this.doc.body?.appendChild(area);
    area.select();
    let ok = false;
    try {
      ok = Boolean(this.doc.execCommand('copy'));
    } catch {
      ok = false;
    }
    area.remove();
    prevFocus?.focus?.();
    return ok;
  }

  async copy(btn, text) {
    let ok = false;
    if (this.clipboard) {
      try {
        await this.clipboard.writeText(text);
        ok = true;
      } catch {
        ok = false;
      }
    }
    if (!ok) {
      ok = this.fallbackCopy(text);
    }
    this.setLabel(btn, ok ? 'check' : 'close', ok ? '已复制' : '失败');
    btn.classList.toggle('copied', ok);
    clearTimeout(this.copyTimers.get(btn));
    const timer = setTimeout(() => {
      this.setLabel(btn, 'copy', '复制');
      btn.classList.remove('copied');
      this.copyTimers.delete(btn);
    }, 1400);
    this.copyTimers.set(btn, timer);
  }

  togglePreview(btn, block) {
    const existing = findFrame(block);
    if (existing) {
      existing.remove();
      this.setLabel(btn, 'play', '预览');
      btn.setAttribute('aria-expanded', 'false');
      return;
    }
    const frame = this.doc.createElement('iframe');
    frame.className = FRAME_CLASS;
    frame.setAttribute('sandbox', '');
    frame.setAttribute('referrerpolicy', 'no-referrer');
    frame.setAttribute('title', 'HTML 预览（脚本已沙箱禁用）');
    frame.setAttribute('srcdoc', buildSrcdoc(codeTextOf(block)));
    block.appendChild(frame);
    this.setLabel(btn, 'close', '源码');
    btn.setAttribute('aria-expanded', 'true');
  }
}
