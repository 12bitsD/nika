import { mountCodeBlockActions } from './code_preview.js';
import { smoothStreamingText } from './fence_tracker.js';
import { onLanguageLoaded } from './highlight.js';
import { setIconText } from './icons.js';
import { renderMarkdown } from './markdown.js';
import { linkifyInlineCodePaths } from './path_links.js';

function buildBlockElement(doc, html) {
  const wrap = doc.createElement('div');
  wrap.className = 'md-block';
  wrap.innerHTML = html;
  wrap.querySelectorAll('.code-copy').forEach((btn) => {
    setIconText(btn, 'copy', '复制', doc);
  });
  wrap.querySelectorAll('.code-preview').forEach((btn) => {
    const open = btn.getAttribute('aria-expanded') === 'true';
    setIconText(btn, open ? 'close' : 'play', open ? '源码' : '预览', doc);
  });
  if (html.includes('code-block')) {
    mountCodeBlockActions(wrap, doc);
  }
  if (html.includes('/')) {
    linkifyInlineCodePaths(wrap, doc);
  }
  return wrap;
}

function preservePreviewFrames(prevEl, nextEl) {
  const prevBlocks = prevEl.querySelectorAll('.code-block');
  const nextBlocks = nextEl.querySelectorAll('.code-block');
  prevBlocks.forEach((block, i) => {
    const frame = Array.from(block.children || []).find(
      (c) => c.tagName === 'IFRAME',
    );
    const target = nextBlocks[i];
    if (frame && target && !target.querySelector('iframe')) {
      target.appendChild(frame);
    }
  });
}

function preserveInteractiveState(prevEl, nextEl) {
  const before = prevEl.querySelectorAll('details');
  const after = nextEl.querySelectorAll('details');
  before.forEach((node, i) => {
    if (after[i]) {
      after[i].open = Boolean(node.open);
    }
  });
  preservePreviewFrames(prevEl, nextEl);
}

export class MarkdownStreamView {
  constructor(doc, host, { render = renderMarkdown } = {}) {
    this.doc = doc;
    this.host = host;
    this.render = render;
    this.stream = render.createStream ? render.createStream() : null;
    this.slots = [];
    this.pendingLangs = new Set();
    this.lastText = '';
    this.lastStreaming = false;
    this.unsubscribe = onLanguageLoaded((lang) => {
      if (this.lastText && this.pendingLangs.has(lang)) {
        this.update(this.lastText, this.lastStreaming);
      }
    });
  }

  sync(blocks) {
    const next = [];
    this.pendingLangs.clear();
    blocks.forEach((block, index) => {
      for (const lang of block.pendingLangs || []) {
        this.pendingLangs.add(lang);
      }
      const prev = this.slots[index];
      if (prev && prev.key === block.key) {
        next.push(prev);
        return;
      }
      const el = buildBlockElement(this.doc, block.html);
      if (prev) {
        preserveInteractiveState(prev.el, el);
        this.host.replaceChild(el, prev.el);
      } else {
        this.host.appendChild(el);
      }
      next.push({ key: block.key, el });
    });
    for (let i = blocks.length; i < this.slots.length; i++) {
      this.host.removeChild(this.slots[i].el);
    }
    this.slots = next;
  }

  computeBlocks(text, streaming) {
    if (this.stream) {
      return this.stream.update(
        text,
        streaming ? (tail) => smoothStreamingText(tail) : (tail) => tail,
        streaming,
      );
    }
    const source = streaming ? smoothStreamingText(text) : text;
    return this.render.blocks(source);
  }

  update(text, streaming = true) {
    this.lastText = text;
    this.lastStreaming = streaming;
    this.sync(this.computeBlocks(text, streaming));
  }

  refresh() {
    this.update(this.lastText, this.lastStreaming);
  }

  finish(text) {
    this.update(text, false);
  }

  dispose() {
    this.unsubscribe?.();
    this.unsubscribe = null;
    this.lastText = '';
    this.pendingLangs.clear();
    this.slots = [];
  }
}
