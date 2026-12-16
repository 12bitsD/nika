import { buildSandboxedHtml } from './artifact_preview.js';
import { isPreviewablePath } from './file_kinds.js';
import { setIconText } from './icons.js';
import { parseInlineCodePath } from './path_links.js';

const LANG_EXT = Object.freeze({
  python: 'py', javascript: 'js', typescript: 'ts', go: 'go', rust: 'rs',
  json: 'json', bash: 'sh', shell: 'sh', sql: 'sql', html: 'html',
  css: 'css', markdown: 'md', md: 'md', yaml: 'yml', xml: 'xml',
  svg: 'svg', mermaid: 'mmd', mmd: 'mmd', htm: 'html',
});

const PREVIEW_LANGS = new Set([
  'html', 'htm', 'xhtml', 'xml', 'svg', 'md', 'markdown', 'mermaid', 'mmd',
]);

function blockLang(block) {
  const raw = block.querySelector?.('.code-lang')?.textContent
    ?.trim().split(/\s+/, 1)[0].toLowerCase();
  return raw || (block.getAttribute('data-lang') || '').toLowerCase();
}

export function mountCodeBlockActions(wrap, doc) {
  const blocks = wrap?.querySelectorAll?.('.code-block') || [];
  for (const block of blocks) {
    const actions = block.querySelector?.('.code-actions');
    if (!actions || actions.querySelector?.('.code-open')) {
      continue;
    }
    const specs = [
      ['code-open', 'data-code-open', 'sidebar', '侧栏', '在侧栏打开'],
      ['code-download', 'data-code-download', 'arrowDown', '下载', '下载为文件'],
      ['code-send', 'data-code-send', 'send', '发给 Agent', '发给 Agent'],
    ];
    for (const [cls, attr, ic, label, title] of specs) {
      const btn = doc.createElement('button');
      btn.type = 'button';
      btn.className = cls;
      btn.setAttribute(attr, '');
      btn.title = title;
      setIconText(btn, ic, label, doc);
      actions.appendChild(btn);
    }
  }
}

function firstLinePath(text) {
  const first = String(text || '').split('\n', 1)[0].trim();
  const m = first.match(/^(?:#|\/\/|--|<!--|;)\s*(?:file:\s*)?([^\s*>]+)/);
  if (!m) {
    return '';
  }
  const parsed = parseInlineCodePath(m[1]);
  return parsed && parsed.path.includes('/') ? parsed.path : '';
}

const FRAME_CLASS = 'code-preview-frame';


function findCodeBlock(target) {
  if (!target || typeof target.closest !== 'function') {
    return null;
  }
  const btn =
    target.closest('[data-code-preview]') ||
    target.closest('[data-code-copy]') ||
    target.closest('[data-code-open]') ||
    target.closest('[data-code-download]') ||
    target.closest('[data-code-send]');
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
  return buildSandboxedHtml(raw, { allowScripts: false });
}

function findFrame(block) {
  return (
    Array.from(block.children || []).find(
      (el) => el.tagName === 'IFRAME' && el.className === FRAME_CLASS,
    ) || null
  );
}

export class CodePreviewController {
  constructor(doc, root, { clipboard, onOpenInDrawer, onSendToAgent } = {}) {
    this.doc = doc;
    this.root = root;
    this.onOpenInDrawer = onOpenInDrawer;
    this.onSendToAgent = onSendToAgent;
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
    const { btn, block } = found;
    const text = codeTextOf(block);
    if (btn.getAttribute('data-code-copy') !== null) {
      void this.copy(btn, text);
    } else if (btn.getAttribute('data-code-open') !== null) {
      const lang = blockLang(block);
      const path = firstLinePath(text);
      if (path && PREVIEW_LANGS.has(lang) && isPreviewablePath(path)) {
        this.onOpenInDrawer?.({ path, lang, preferPreview: true });
      } else if (path) {
        this.onOpenInDrawer?.({ path });
      } else {
        const name = 'snippet.' + (LANG_EXT[lang] || 'txt');
        this.onOpenInDrawer?.({ snippet: { name, lang, text } });
      }
    } else if (btn.getAttribute('data-code-download') !== null) {
      this.download(block, text);
    } else if (btn.getAttribute('data-code-send') !== null) {
      const lang = blockLang(block);
      const path = firstLinePath(text);
      const capped = text.slice(0, 16384);
      const ref = path ? ' `' + path + '`' : '';
      this.onSendToAgent?.({
        text: '请看下这段代码' + ref + '：\n```' + lang + '\n' + capped + '\n```',
        path,
        lang,
      });
    } else {
      this.togglePreview(btn, block);
    }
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

  download(block, text) {
    if (typeof Blob !== 'function' || !globalThis.URL?.createObjectURL) {
      return;
    }
    const lang = blockLang(block);
    const path = firstLinePath(text);
    const name = path
      ? path.split('/').pop()
      : 'snippet.' + (LANG_EXT[lang] || 'txt');
    const blob = new Blob([text], { type: 'text/plain;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const link = this.doc.createElement('a');
    link.href = url;
    link.download = name;
    this.doc.body?.appendChild?.(link);
    link.click?.();
    link.remove?.();
    setTimeout(() => URL.revokeObjectURL?.(url), 1000);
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
