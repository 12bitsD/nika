import { smoothStreamingText } from './fence_tracker.js';
import { renderMarkdown } from './markdown.js';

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
