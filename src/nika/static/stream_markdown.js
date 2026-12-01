import { renderMarkdown } from './markdown.js';

const PARTIAL_FENCE_RE = /(^|\n)[ \t]*`{1,2}$/;
const PENDING_TABLE_RE = /(^|\n\n)(?:[ \t]*\|[^\n]*|[^\n]*\|[ \t]*)$/;
const FENCE_OPEN_RE = /^ {0,3}(`{3,}|~{3,})(.*)$/;
const FENCE_CLOSE_RE = /^ {0,3}(`{3,}|~{3,})[ \t]*$/;
const RAW_HTML_OPEN_RE = /^ {0,3}<(pre|script|style|textarea)\b/i;
const HTML_BLOCK_OPEN_RE = /^ {0,3}(?:<\/?[a-z][a-z0-9]*\b|<!--)/;

class FenceTracker {
  constructor() {
    this.open = '';
    this.rawTag = '';
    this.htmlBlock = false;
  }

  scan(lines) {
    for (const line of lines) {
      this.feed(line);
    }
    return this.open;
  }

  feed(line) {
    if (this.rawTag) {
      if (line.toLowerCase().includes('</' + this.rawTag)) {
        this.rawTag = '';
      }
      return;
    }
    if (this.htmlBlock) {
      this.htmlBlock = line.trim() !== '';
      return;
    }
    if (this.open) {
      this.scanClose(line);
      return;
    }
    this.scanOpen(line);
  }

  scanClose(line) {
    const end = line.match(FENCE_CLOSE_RE);
    const sameChar = end && end[1][0] === this.open[0];
    if (sameChar && end[1].length >= this.open.length) {
      this.open = '';
    }
  }

  scanOpen(line) {
    const raw = line.match(RAW_HTML_OPEN_RE);
    if (raw) {
      const tag = raw[1].toLowerCase();
      this.rawTag = line.toLowerCase().includes('</' + tag) ? '' : tag;
      return;
    }
    if (HTML_BLOCK_OPEN_RE.test(line)) {
      this.htmlBlock = true;
      return;
    }
    const start = line.match(FENCE_OPEN_RE);
    if (start && (start[1][0] !== '`' || !start[2].includes('`'))) {
      this.open = start[1];
    }
  }
}

function openFence(text) {
  return new FenceTracker().scan(text.split('\n'));
}

export function smoothStreamingText(text) {
  const raw = String(text ?? '');
  const fence = openFence(raw);
  if (fence) {
    const sep = raw.endsWith('\n') ? '' : '\n';
    return raw + sep + fence;
  }
  return raw
    .replace(PARTIAL_FENCE_RE, '$1')
    .replace(PENDING_TABLE_RE, '$1');
}

function buildBlockElement(doc, html) {
  const wrap = doc.createElement('div');
  wrap.className = 'md-block';
  wrap.innerHTML = html;
  return wrap;
}

function preserveOpenDetails(prevEl, nextEl) {
  const before = prevEl.querySelectorAll('details');
  const after = nextEl.querySelectorAll('details');
  before.forEach((node, i) => {
    if (after[i]) {
      after[i].open = Boolean(node.open);
    }
  });
}

export class MarkdownStreamView {
  constructor(doc, host, { render = renderMarkdown } = {}) {
    this.doc = doc;
    this.host = host;
    this.render = render;
    this.slots = [];
  }

  sync(blocks) {
    const next = [];
    blocks.forEach((block, index) => {
      const prev = this.slots[index];
      if (prev && prev.key === block.key) {
        next.push(prev);
        return;
      }
      const el = buildBlockElement(this.doc, block.html);
      if (prev) {
        preserveOpenDetails(prev.el, el);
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

  update(text, streaming = true) {
    const source = streaming ? smoothStreamingText(text) : text;
    this.sync(this.render.blocks(source));
  }

  finish(text) {
    this.update(text, false);
  }
}
