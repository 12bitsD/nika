import {
  advanceColumn,
  canListInterruptParagraph,
  expandQuoteTab,
  HTML_BLOCK_OPEN_RE,
  htmlDelimiterStart,
  HTML_TYPE7_RE,
  isParagraphLine,
  leadingQuoteDepth,
  LIST_MARKER_RE,
  listMarkerSpan,
  matchFence,
  nestedQuoteColumn,
  prefixQuoteDepth,
  quotePattern,
  RAW_HTML_OPEN_RE,
  splitContainerLine,
  stripQuotes,
} from './block_containers.js';
import { holdTrailingTableCandidate } from './stream_state.js';

const PARTIAL_FENCE_RE = /(^|\n)[ \t]*`{1,2}$/;
const PENDING_TABLE_RE = /(^|\n\n)(?:[ \t]*\|[^\n]*|[^\n]*\|[ \t]*)$/;

class FenceTracker {
  constructor() {
    this.open = '';
    this.indent = '';
    this.prefix = '';
    this.openInList = false;
    this.rawTag = '';
    this.htmlEnd = '';
    this.htmlBlock = false;
    this.htmlQuoteRe = null;
    this.htmlInList = false;
    this.htmlListIndent = 0;
    this.lists = [];
    this.listIndent = 0;
    this.quoteRe = null;
    this.prevQuoteDepth = 0;
    this.inParagraph = false;
    this.suppressedList = false;
  }

  scan(lines) {
    for (const line of lines) {
      this.feed(line.endsWith('\r') ? line.slice(0, -1) : line);
    }
    const indent = this.open ? this.prefix + this.indent : '';
    return { fence: this.open, indent };
  }

  feed(line) {
    const row = expandQuoteTab(line, this.listIndent, this.listDepth());
    if (this.rawTag || this.htmlEnd || this.htmlBlock) {
      if (this.htmlContainerExits(row)) {
        this.clearHtmlState();
      } else {
        this.consumeHtmlLine(row);
        return;
      }
    }
    if (this.open) {
      if (this.exitsContainer(row)) {
        this.resetFence();
        this.scanOpen(row);
        return;
      }
      this.scanClose(row);
      return;
    }
    this.scanOpen(row);
  }

  topList() { return this.lists[this.lists.length - 1] || null; }

  listDepth() { return this.topList()?.quoteDepth ?? 0; }

  syncListIndent() { this.listIndent = this.topList()?.indent ?? 0; }

  popDeeperQuotes(depth) {
    while (this.lists.length && this.listDepth() > depth) {
      this.lists.pop();
    }
    this.syncListIndent();
  }

  pushList(span, depth) {
    this.popDeeperQuotes(depth);
    this.popListsBelow(span.markerCol, depth);
    this.lists.push({ indent: span.indent, quoteDepth: depth });
    this.syncListIndent();
  }

  popListsBelow(spaces, depth) {
    while (
      this.lists.length &&
      this.listDepth() === depth &&
      this.listIndent > spaces
    ) {
      this.lists.pop();
      this.syncListIndent();
    }
  }

  clearHtmlState() {
    this.rawTag = '';
    this.htmlEnd = '';
    this.htmlBlock = false;
    this.htmlQuoteRe = null;
    this.htmlInList = false;
    this.htmlListIndent = 0;
  }

  htmlContainerExits(line) {
    if (this.htmlQuoteRe && !this.htmlQuoteRe.test(line)) {
      return true;
    }
    if (!this.htmlInList) { return false; }
    const content = this.htmlQuoteRe
      ? line.replace(this.htmlQuoteRe, '')
      : line;
    if (!content.trim()) { return false; }
    const spaces = advanceColumn(content.match(/^[ \t]*/)[0], 0);
    return spaces < this.htmlListIndent;
  }

  consumeHtmlLine(line) {
    const content = this.htmlQuoteRe
      ? line.replace(this.htmlQuoteRe, '')
      : line;
    if (this.rawTag && content.toLowerCase().includes('</' + this.rawTag)) {
      this.clearHtmlState();
      return;
    }
    if (this.htmlEnd && content.includes(this.htmlEnd)) {
      this.clearHtmlState();
      return;
    }
    if (this.htmlBlock && !content.trim()) {
      this.clearHtmlState();
    }
  }

  resetFence() {
    this.open = '';
    this.indent = '';
    this.prefix = '';
    this.openInList = false;
    this.quoteRe = null;
  }

  exitsContainer(line) {
    if (this.quoteRe && !this.quoteRe.test(line)) {
      return true;
    }
    const content = this.quoteRe ? line.replace(this.quoteRe, '') : line;
    if (!content.trim() || !this.openInList) { return false; }
    const spaces = advanceColumn(content.match(/^[ \t]*/)[0], 0);
    if (spaces < this.listIndent) {
      return true;
    }
    const m = stripQuotes(line).match(LIST_MARKER_RE);
    return Boolean(m && m[1].length < this.listIndent);
  }

  scanClose(line) {
    const text = this.quoteRe ? line.replace(this.quoteRe, '') : line;
    const end = matchFence(text, this.listIndent + 3, false);
    const sameChar = end && end[2][0] === this.open[0];
    if (sameChar && end[2].length >= this.open.length) {
      this.resetFence();
    }
  }

  scanHtmlOpen(body) {
    const delim = htmlDelimiterStart(body);
    if (delim) {
      if (!body.includes(delim, 1)) {
        this.htmlEnd = delim;
      }
      return true;
    }
    const raw = body.match(RAW_HTML_OPEN_RE);
    if (raw) {
      const tag = raw[1].toLowerCase();
      this.rawTag = body.toLowerCase().includes('</' + tag) ? '' : tag;
      return true;
    }
    if (HTML_BLOCK_OPEN_RE.test(body)) {
      this.htmlBlock = true;
      return true;
    }
    if (!this.inParagraph && HTML_TYPE7_RE.test(body)) {
      this.htmlBlock = true;
      return true;
    }
    return false;
  }

  interruptsParagraph(body) {
    return Boolean(
      matchFence(body, 3, true) ||
      htmlDelimiterStart(body) ||
      RAW_HTML_OPEN_RE.test(body) ||
      HTML_BLOCK_OPEN_RE.test(body)
    );
  }

  exitExitedQuoteLists(ctx) {
    const opts = {
      spaces: ctx.spaces, listIndent: this.listIndent, wasPara: ctx.wasPara,
    };
    const lazy =
      ctx.wasPara &&
      isParagraphLine(ctx.body, opts) &&
      !this.interruptsParagraph(ctx.body);
    if (!lazy) {
      this.popDeeperQuotes(ctx.depth);
    }
  }

  exitUnindentedQuoteList(line, depth) {
    if (depth <= this.listDepth() || !this.lists.length) { return; }
    const col = nestedQuoteColumn(line, this.listDepth());
    if (col !== -1 && col < this.listIndent) {
      this.lists = [];
      this.syncListIndent();
    }
  }

  syncListsForLine(line, ctx) {
    if (this.listDepth() > ctx.depth) {
      this.exitExitedQuoteLists(ctx);
      return;
    }
    this.exitUnindentedQuoteList(line, ctx.depth);
  }

  resolveList(line, depth, wasPara) {
    const span = listMarkerSpan(line);
    this.suppressedList = false;
    if (!span) { return null; }
    const sibling =
      this.lists.length > 0 &&
      this.listDepth() === depth &&
      span.markerCol < this.listIndent;
    if (wasPara && !sibling && !canListInterruptParagraph(line)) {
      this.suppressedList = true;
      return null;
    }
    this.exitUnindentedQuoteList(line, depth);
    this.pushList(span, depth);
    return span;
  }

  lineContext(line) {
    const depth = leadingQuoteDepth(line);
    const wasPara = this.inParagraph && depth <= this.prevQuoteDepth;
    this.prevQuoteDepth = depth;
    const list = this.resolveList(line, depth, wasPara);
    const { prefix, text, spaces, body } = splitContainerLine(
      line, this.listIndent,
    );
    if (list === null && !this.suppressedList) {
      this.syncListsForLine(line, { body, spaces, depth, wasPara });
    }
    const inList = prefixQuoteDepth(prefix) === this.listDepth();
    return { prefix, text, body, spaces, depth, wasPara, list, inList };
  }

  openBlock(ctx) {
    const before = ctx.inList ? this.listIndent : 0;
    const candidate = matchFence(ctx.text, before + 3, true);
    if (!this.scanHtmlOpen(ctx.body) && !candidate) { return false; }
    if (ctx.list === null && ctx.inList) {
      this.popListsBelow(ctx.spaces, ctx.depth);
    }
    const base = ctx.inList ? this.listIndent : 0;
    if (!ctx.wasPara && ctx.spaces >= base + 4) {
      this.clearHtmlState();
      return false;
    }
    const start = matchFence(ctx.text, base + 3, true);
    this.inParagraph = false;
    if (start) {
      this.openFence(ctx, start);
    } else {
      this.openHtml(ctx);
    }
    return true;
  }

  openFence(ctx, start) {
    const base = ctx.inList ? 0 : this.listIndent;
    this.prefix = ctx.prefix;
    this.indent = start[1];
    this.open = start[2];
    this.openInList = ctx.inList && this.listIndent > 0;
    this.quoteRe = quotePattern(ctx.prefix, base, this.listDepth());
  }

  openHtml(ctx) {
    const base = ctx.inList ? 0 : this.listIndent;
    this.htmlInList = ctx.inList && this.listIndent > 0;
    this.htmlListIndent = this.listIndent;
    this.htmlQuoteRe = quotePattern(ctx.prefix, base, this.listDepth());
  }

  scanOpen(line) {
    const ctx = this.lineContext(line);
    if (this.suppressedList) {
      this.inParagraph = true;
      return;
    }
    if (ctx.list?.widePadding) {
      this.inParagraph = false;
      return;
    }
    if (this.openBlock(ctx)) {
      return;
    }
    const base = ctx.inList ? this.listIndent : 0;
    const nextPara = isParagraphLine(ctx.body, {
      spaces: ctx.spaces, listIndent: base, wasPara: ctx.wasPara,
    });
    const dedented =
      ctx.text.trim() && ctx.list === null && ctx.spaces < this.listIndent;
    if (dedented && !(ctx.wasPara && nextPara)) {
      this.popListsBelow(ctx.spaces, ctx.depth);
    }
    this.inParagraph = nextPara;
  }
}

export function smoothStreamingText(text) {
  const raw = String(text ?? '');
  const { fence, indent } = new FenceTracker().scan(raw.split('\n'));
  if (fence) {
    const sep = raw.endsWith('\n') ? '' : '\n';
    return raw + sep + indent + fence;
  }
  const noPartialFence = raw.replace(PARTIAL_FENCE_RE, '$1');
  const heldTable = holdTrailingTableCandidate(noPartialFence);
  return heldTable === noPartialFence
    ? heldTable.replace(PENDING_TABLE_RE, '$1')
    : heldTable;
}
