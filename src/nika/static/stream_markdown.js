import { renderMarkdown } from './markdown.js';

const PARTIAL_FENCE_RE = /(^|\n)[ \t]*`{1,2}$/;
const PENDING_TABLE_RE = /(^|\n\n)(?:[ \t]*\|[^\n]*|[^\n]*\|[ \t]*)$/;
const FENCE_OPEN_RE = /^[ \t]{0,3}(`{3,}|~{3,})(.*)$/;
const FENCE_CLOSE_RE = /^[ \t]{0,3}(`{3,}|~{3,})[ \t]*$/;

function openFence(text) {
  let open = '';
  for (const line of text.split('\n')) {
    if (!open) {
      const start = line.match(FENCE_OPEN_RE);
      const isBacktickInfo = start && start[1][0] === '`';
      if (start && (!isBacktickInfo || !start[2].includes('`'))) {
        open = start[1];
      }
      continue;
    }
    const end = line.match(FENCE_CLOSE_RE);
    if (end && end[1][0] === open[0] && end[1].length >= open.length) {
      open = '';
    }
  }
  return open;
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
    if (node.open && after[i]) {
      after[i].open = true;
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

  clear() {
    for (const slot of this.slots) {
      slot.el.remove();
    }
    this.slots = [];
  }
}
