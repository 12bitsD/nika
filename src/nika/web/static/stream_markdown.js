import { mountCodeBlockActions } from './code_preview.js';
import { smoothStreamingText } from './fence_tracker.js';
import { highlightCode, onLanguageLoaded } from './highlight.js';
import { setIconText } from './icons.js';
import { renderMarkdown } from './markdown.js';
import { hydrateMathElements, onKatexLoaded } from './math_render.js';
import {
  linkifyInlineCodePaths,
  linkifyWorkspaceAnchors,
} from './path_links.js';
import {
  initialBlockState,
  isBlockBusy,
  planBlockAction,
  transitionBlock,
} from './stream_state.js';

function buildBlockElement(doc, html) {
  const wrap = doc.createElement('div');
  wrap.className = 'md-block';
  wrap.innerHTML = html;
  if (html.includes('data-md-math')) {
    hydrateMathElements(wrap, { doc });
  }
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
  if (html.includes('<a ')) {
    linkifyWorkspaceAnchors(wrap, doc);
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

function preserveChatImages(prevEl, nextEl) {
  const prevImgs = Array.from(prevEl.querySelectorAll?.('img') || []);
  const nextImgs = Array.from(nextEl.querySelectorAll?.('img') || []);
  const n = Math.min(prevImgs.length, nextImgs.length);
  for (let i = 0; i < n; i += 1) {
    const oldImg = prevImgs[i];
    const newImg = nextImgs[i];
    const lazySrc = oldImg.dataset?.lazySrc || '';
    if (
      oldImg.dataset?.chatHardened !== '1' ||
      !lazySrc ||
      lazySrc !== (newImg.dataset?.lazySrc || '') ||
      (oldImg.getAttribute?.('alt') || '') !== (newImg.getAttribute?.('alt') || '') ||
      !newImg.parentNode
    ) {
      continue;
    }
    newImg._chatUnobserve?.();
    if (newImg._chatHelper?.parentNode) {
      newImg._chatHelper.parentNode.removeChild(newImg._chatHelper);
    }
    newImg.parentNode.replaceChild(oldImg, newImg);
    if (oldImg._chatHelper && oldImg.parentNode) {
      oldImg.parentNode.insertBefore(oldImg._chatHelper, oldImg);
    }
  }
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
  preserveChatImages(prevEl, nextEl);
}

function containsNode(root, node) {
  return Boolean(root && node && typeof root.contains === 'function' && root.contains(node));
}

export class MarkdownStreamView {
  constructor(doc, host, { render = renderMarkdown, onPreserveAnchor = null } = {}) {
    this.doc = doc;
    this.host = host;
    this.render = render;
    this.onPreserveAnchor = onPreserveAnchor;
    this.stream = render.createStream ? render.createStream() : null;
    this.slots = [];
    this.pendingLangs = new Set();
    this.lastText = '';
    this.lastStreaming = false;
    this._releaseBound = false;
    this._onRelease = () => this.flushDeferred();
    this.unsubscribe = onLanguageLoaded((lang) => {
      if (!this.lastText || !this.pendingLangs.has(lang)) {
        return;
      }
      const apply = () => {
        this.stream?.refreshLoadedLangs?.();
        const snap = this.snapshotInteraction();
        let patchedAny = false;
        let deferredAny = false;
        for (const slot of this.slots) {
          const blocks = slot.el?.querySelectorAll?.('.code-block') || [];
          for (const block of blocks) {
            if (block.getAttribute('data-lang') !== lang) {
              continue;
            }
            const codeEl = block.querySelector('code');
            if (!codeEl) {
              continue;
            }
            if (this.hasBusyNode(codeEl, snap)) {
              slot.dirty = true;
              slot.state = transitionBlock(slot.state, {
                type: this.lastStreaming ? 'delta' : 'seal',
                busy: true,
                inPlace: false,
              });
              deferredAny = true;
              continue;
            }
            codeEl.innerHTML = highlightCode(codeEl.textContent, lang);
            slot.key = slot.key.replace(':pending-hl', '');
            slot.state = transitionBlock(slot.state, { type: 'hljs-loaded' });
            patchedAny = true;
          }
        }
        if (deferredAny) {
          this.armReleaseListener();
        }
        if (!patchedAny && !deferredAny) {
          this.update(this.lastText, this.lastStreaming);
        }
      };
      if (this.onPreserveAnchor) {
        this.onPreserveAnchor(apply);
      } else {
        apply();
      }
    });
    this.unsubscribeMath = onKatexLoaded(() => {
      if (!this.lastText) {
        return;
      }
      const apply = () => hydrateMathElements(this.host, { doc: this.doc });
      if (this.onPreserveAnchor) {
        this.onPreserveAnchor(apply);
      } else {
        apply();
      }
    });
  }

  snapshotInteraction() {
    const sel = this.doc.getSelection?.();
    return {
      activeElement: this.doc.activeElement || null,
      collapsed: !sel || sel.isCollapsed || !(sel.rangeCount > 0),
      anchorNode: sel?.anchorNode || null,
      focusNode: sel?.focusNode || null,
    };
  }

  hasBusyNode(el, snap = null) {
    const s = snap || this.snapshotInteraction();
    const hasSelection = Boolean(
      !s.collapsed &&
        (containsNode(el, s.anchorNode) || containsNode(el, s.focusNode)),
    );
    return isBlockBusy({
      hasSelection,
      hasFocus: containsNode(el, s.activeElement),
    });
  }

  tryPatchCodeBlock(prevEl, html, busy, snap = null) {
    const s = snap || this.snapshotInteraction();
    const prevBlock = prevEl?.querySelector?.('.code-block');
    if (!prevBlock) {
      return false;
    }
    const tpl = this.doc.createElement('div');
    tpl.innerHTML = html;
    const nextBlock = tpl.querySelector?.('.code-block');
    if (!nextBlock) {
      return false;
    }
    if (prevBlock.getAttribute('data-lang') !== nextBlock.getAttribute('data-lang')) {
      return false;
    }
    const prevCode = prevBlock.querySelector('code');
    const nextCode = nextBlock.querySelector('code');
    if (!prevCode || !nextCode || !prevBlock.querySelector('.code-actions')) {
      return false;
    }
    const nextText = nextCode.textContent;
    const sameText = prevCode.textContent === nextText;
    const needsHighlightSwap = prevCode.innerHTML !== nextCode.innerHTML;
    if (busy) {
      if (!sameText) {
        const prevText = prevCode.textContent;
        const codeBusy = this.hasBusyNode(prevCode, s);
        if (!codeBusy) {
          // Focus is on a toolbar button, not inside <code>; safe to update text.
          prevCode.textContent = nextText;
          preservePreviewFrames(prevEl, tpl);
          return needsHighlightSwap ? 'patched-dirty' : 'patched';
        }
        if (!nextText.startsWith(prevText)) {
          return 'defer';
        }
        // Blink clears Selection ranges when mutating CharacterData.data of a
        // selected Text node. Append/extend ONLY an unselected trailing Text
        // node so the user's selected prefix Text node is never touched.
        const suffix = nextText.slice(prevText.length);
        const last = prevCode.lastChild;
        if (
          last &&
          last.nodeType === 3 &&
          !containsNode(last, s.anchorNode) &&
          !containsNode(last, s.focusNode)
        ) {
          last.data += suffix;
        } else if (suffix) {
          prevCode.appendChild(this.doc.createTextNode(suffix));
        }
        preservePreviewFrames(prevEl, tpl);
        return needsHighlightSwap ? 'patched-dirty' : 'patched';
      }
      if (needsHighlightSwap) {
        return 'defer';
      }
    } else {
      if (needsHighlightSwap) {
        prevCode.innerHTML = nextCode.innerHTML;
      } else if (!sameText) {
        if (prevCode.childNodes?.length === 1 && prevCode.firstChild?.nodeType === 3) {
          prevCode.firstChild.data = nextText;
        } else {
          prevCode.textContent = nextText;
        }
      }
    }
    const prevLang = prevBlock.querySelector('.code-lang');
    const nextLang = nextBlock.querySelector('.code-lang');
    if (prevLang && nextLang && prevLang.textContent !== nextLang.textContent) {
      prevLang.textContent = nextLang.textContent;
    }
    preservePreviewFrames(prevEl, tpl);
    return 'patched';
  }

  armReleaseListener() {
    if (this._releaseBound) {
      return;
    }
    this._releaseBound = true;
    this.doc.addEventListener?.('selectionchange', this._onRelease);
    this.doc.addEventListener?.('focusin', this._onRelease);
    this.doc.addEventListener?.('pointerup', this._onRelease);
    this.doc.addEventListener?.('keyup', this._onRelease);
  }

  disarmReleaseListener() {
    if (!this._releaseBound) {
      return;
    }
    this._releaseBound = false;
    this.doc.removeEventListener?.('selectionchange', this._onRelease);
    this.doc.removeEventListener?.('focusin', this._onRelease);
    this.doc.removeEventListener?.('pointerup', this._onRelease);
    this.doc.removeEventListener?.('keyup', this._onRelease);
  }

  flushDeferred() {
    const snap = this.snapshotInteraction();
    if (!this.slots.some((s) => s.dirty && !this.hasBusyNode(s.el, snap))) {
      if (!this.slots.some((s) => s.dirty)) {
        this.disarmReleaseListener();
      }
      return;
    }
    for (const slot of this.slots) {
      if (slot.dirty && !this.hasBusyNode(slot.el, snap)) {
        slot.state = transitionBlock(slot.state, { type: 'release' });
      }
    }
    this.sync(this.computeBlocks(this.lastText, this.lastStreaming), snap);
    if (!this.slots.some((s) => s.dirty)) {
      this.disarmReleaseListener();
    }
  }

  sync(blocks, snap = null) {
    const interaction = snap || this.snapshotInteraction();
    const next = [];
    this.pendingLangs.clear();
    blocks.forEach((block, index) => {
      for (const lang of block.pendingLangs || []) {
        this.pendingLangs.add(lang);
      }
      const prev = this.slots[index];
      const busy = prev ? this.hasBusyNode(prev.el, interaction) : false;
      if (
        prev &&
        prev.key === block.key &&
        !prev.dirty &&
        !prev.state.pendingSync &&
        (this.lastStreaming || prev.state.sealed)
      ) {
        prev.state = transitionBlock(prev.state, {
          type: 'delta',
          busy,
          inPlace: true,
        });
        next.push(prev);
        return;
      }
      if (prev) {
        const prevBlock = prev.el?.querySelector?.('.code-block');
        const nextHasCode = block.html.includes('code-block');
        const canPatchCode = Boolean(prevBlock && nextHasCode);
        const action = planBlockAction({
          sameKey: prev.key === block.key,
          dirty: Boolean(prev.dirty),
          busy,
          canPatchCode,
          needsHighlightSwap: false,
        });
        if (action === 'keep') {
          if (!this.lastStreaming && !prev.state.sealed) {
            prev.state = transitionBlock(prev.state, { type: 'seal', busy: false });
          }
          next.push(prev);
          return;
        }
        if (canPatchCode) {
          const patched = this.tryPatchCodeBlock(
            prev.el,
            block.html,
            busy,
            interaction,
          );
          if (patched === 'patched' || patched === 'patched-dirty') {
            prev.key = block.key;
            prev.dirty = patched === 'patched-dirty';
            if (prev.dirty) {
              this.armReleaseListener();
            }
            prev.state = transitionBlock(prev.state, {
              type: 'delta',
              busy: false,
              inPlace: true,
            });
            next.push(prev);
            return;
          }
          if (patched === 'defer') {
            prev.dirty = true;
            prev.state = transitionBlock(prev.state, {
              type: 'delta',
              busy: true,
              inPlace: false,
            });
            this.armReleaseListener();
            next.push(prev);
            return;
          }
        } else if (action === 'defer') {
          prev.dirty = true;
          prev.state = transitionBlock(prev.state, {
            type: 'delta',
            busy: true,
            inPlace: false,
          });
          this.armReleaseListener();
          next.push(prev);
          return;
        }
      }
      const el = buildBlockElement(this.doc, block.html);
      this.onBlockMounted?.(el);
      const prevEpoch = prev?.state?.domEpoch ?? -1;
      if (prev) {
        preserveInteractiveState(prev.el, el);
        this.host.replaceChild(el, prev.el);
      } else {
        this.host.appendChild(el);
      }
      next.push({
        key: block.key,
        el,
        dirty: false,
        state: transitionBlock(
          { ...initialBlockState(this.lastStreaming), domEpoch: prevEpoch },
          { type: 'synced' },
        ),
      });
    });
    for (let i = blocks.length; i < this.slots.length; i++) {
      this.host.removeChild(this.slots[i].el);
    }
    this.slots = next;
    if (!this.slots.some((s) => s.dirty)) {
      this.disarmReleaseListener();
    }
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

  update(text, streaming = true, { selection = null } = {}) {
    this.lastText = text;
    this.lastStreaming = streaming;
    const snap = selection || this.snapshotInteraction();
    this.sync(this.computeBlocks(text, streaming), snap);
  }

  refresh() {
    this.update(this.lastText, this.lastStreaming);
  }

  finish(text, { selection = null } = {}) {
    const snap = selection || this.snapshotInteraction();
    for (const slot of this.slots) {
      slot.state = transitionBlock(slot.state, {
        type: 'seal',
        busy: this.hasBusyNode(slot.el, snap),
      });
    }
    this.update(text, false, { selection: snap });
  }

  dispose() {
    this.unsubscribe?.();
    this.unsubscribe = null;
    this.unsubscribeMath?.();
    this.unsubscribeMath = null;
    this.disarmReleaseListener();
    this.lastText = '';
    this.pendingLangs.clear();
    this.slots = [];
  }
}
