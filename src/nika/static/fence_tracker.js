const PARTIAL_FENCE_RE = /(^|\n)[ \t]*`{1,2}$/;
const PENDING_TABLE_RE = /(^|\n\n)(?:[ \t]*\|[^\n]*|[^\n]*\|[ \t]*)$/;
const FENCE_LINE_RE = /^( *)(`{3,}|~{3,})(.*)$/;
const LIST_MARKER_RE = /^( {0,3})((?:[*+-]|\d{1,9}[.)]))([ \t]+)/;
const RAW_HTML_OPEN_RE = /^ {0,3}<(pre|script|style|textarea)\b/i;
const HTML_BLOCK_TAGS =
  'address|article|aside|base|blockquote|body|caption|center|col|colgroup|' +
  'dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|' +
  'h[1-6]|head|header|hr|html|iframe|legend|li|link|main|menu|nav|ol|p|' +
  'search|section|summary|table|tbody|td|tfoot|th|thead|title|tr|track|ul';
const HTML_BLOCK_OPEN_RE = new RegExp(
  `^ {0,3}</?(?:${HTML_BLOCK_TAGS})(?:\\s|/?>|$)`,
  'i',
);
const CONTAINER_PREFIX_RE =
  /^(?: {0,3}(?:(?:[*+-]|\d{1,9}[.)])[ \t]+|>[ \t]?))+/;
const LEADING_QUOTES_RE = /^(?: {0,3}>[ \t]?)+/;
const THEMATIC_BREAK_RE =
  /^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})[ \t]*$/;
const SETEXT_RE = /^ {0,3}(?:=+[ \t]*|-+[ \t]*)$/;
const HTML_TYPE7_RE = new RegExp(
  '^ {0,3}</?[A-Za-z][A-Za-z0-9-]*' +
    '(?:\\s+[A-Za-z_:][\\w.:-]*' +
    '(?:\\s*=\\s*(?:[^\\s"\'=<>`]+|\'[^\']*\'|"[^"]*"))?)*' +
    '\\s*/?>[ \\t]*$',
);

function stripQuotes(line) {
  return line.replace(LEADING_QUOTES_RE, '');
}

function isParagraphLine(body, { spaces, listIndent, wasPara }) {
  if (!body.trim() || /^ {0,3}#{1,6}(?:\s|$)/.test(body)) {
    return false;
  }
  if (THEMATIC_BREAK_RE.test(body) || LIST_MARKER_RE.test(body)) {
    return false;
  }
  if (wasPara && SETEXT_RE.test(body)) {
    return false;
  }
  if (!wasPara && spaces >= listIndent + 4) {
    return false;
  }
  return true;
}

function containerCloserPrefix(line) {
  const m = line.match(CONTAINER_PREFIX_RE);
  if (!m) {
    return '';
  }
  return m[0].replace(
    /([*+-]|\d{1,9}[.)])([ \t]+)/g,
    (_, mark, ws) => ' '.repeat(mark.length + ws.replace(/\t/g, '    ').length),
  );
}

function htmlDelimiterStart(body) {
  const s = body.replace(/^ {0,3}/, '');
  if (s.startsWith('<!--')) {
    return '-->';
  }
  if (s.startsWith('<![CDATA[')) {
    return ']]>';
  }
  if (s.startsWith('<?')) {
    return '?>';
  }
  if (/^<![A-Za-z]/.test(s)) {
    return '>';
  }
  return '';
}

function listContentIndent(line) {
  const m = stripQuotes(line).match(LIST_MARKER_RE);
  if (!m) {
    return -1;
  }
  return m[1].length + m[2].length + m[3].replace(/\t/g, '    ').length;
}

function quotePattern(closerPrefix) {
  const idx = closerPrefix.lastIndexOf('>');
  if (idx === -1) {
    return null;
  }
  const head = closerPrefix.slice(0, idx);
  const lead = head.match(/^ */)[0].length;
  const rest = head.slice(lead).replace(/> ?/g, '>[ \\t]?');
  return new RegExp(`^ {${lead},${lead + 3}}${rest}>[ \\t]?`);
}

function matchFence(line, maxIndent, opening) {
  const m = line.match(FENCE_LINE_RE);
  if (!m || m[1].length > maxIndent) {
    return null;
  }
  if (opening && m[2][0] === '`' && m[3].includes('`')) {
    return null;
  }
  if (!opening && m[3].trim() !== '') {
    return null;
  }
  return m;
}

class FenceTracker {
  constructor() {
    this.open = '';
    this.indent = '';
    this.prefix = '';
    this.rawTag = '';
    this.htmlEnd = '';
    this.htmlBlock = false;
    this.htmlQuoteRe = null;
    this.htmlListIndent = 0;
    this.htmlListInQuote = false;
    this.listIndent = 0;
    this.listInQuote = false;
    this.quoteRe = null;
    this.inParagraph = false;
  }

  scan(lines) {
    for (const line of lines) {
      this.feed(line);
    }
    const indent = this.open ? this.prefix + this.indent : '';
    return { fence: this.open, indent };
  }

  feed(line) {
    if (this.rawTag || this.htmlEnd || this.htmlBlock) {
      if (this.htmlContainerExits(line)) {
        this.clearHtmlState();
      } else {
        this.consumeHtmlLine(line);
        return;
      }
    }
    if (this.open) {
      if (this.exitsContainer(line)) {
        this.resetFence();
        this.scanOpen(line);
        return;
      }
      this.scanClose(line);
      return;
    }
    this.scanOpen(line);
  }

  clearHtmlState() {
    this.rawTag = '';
    this.htmlEnd = '';
    this.htmlBlock = false;
    this.htmlQuoteRe = null;
    this.htmlListIndent = 0;
    this.htmlListInQuote = false;
  }

  htmlContainerExits(line) {
    if (this.htmlQuoteRe && !this.htmlQuoteRe.test(line)) {
      return true;
    }
    if (!this.htmlListIndent) {
      return false;
    }
    const content = this.htmlQuoteRe
      ? line.replace(this.htmlQuoteRe, '')
      : line;
    if (!content.trim()) {
      return false;
    }
    const checkList = !this.htmlQuoteRe || this.htmlListInQuote;
    return checkList && content.match(/^ */)[0].length < this.htmlListIndent;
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
    this.quoteRe = null;
  }

  exitsContainer(line) {
    if (this.quoteRe && !this.quoteRe.test(line)) {
      return true;
    }
    const content = this.quoteRe ? line.replace(this.quoteRe, '') : line;
    if (!content.trim()) {
      return false;
    }
    const spaces = content.match(/^ */)[0].length;
    const checkList = !this.quoteRe || this.listInQuote;
    if (!checkList) {
      return false;
    }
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

  clampListIndent(list, spaces, wasPara) {
    if (list !== -1 || spaces >= this.listIndent) {
      return;
    }
    this.listIndent = wasPara ? 0 : spaces;
    if (!this.listIndent) {
      this.listInQuote = false;
    }
  }

  scanOpen(line) {
    const wasPara = this.inParagraph;
    const prefix = containerCloserPrefix(line);
    const list = listContentIndent(line);
    if (list !== -1) {
      this.listIndent = list;
      this.listInQuote = LEADING_QUOTES_RE.test(line);
    }
    const text = line.replace(CONTAINER_PREFIX_RE, '');
    const spaces = text.match(/^ */)[0].length;
    const body = text.slice(Math.min(this.listIndent, spaces));
    if (this.scanHtmlOpen(body)) {
      this.clampListIndent(list, spaces, wasPara);
      this.htmlQuoteRe = quotePattern(prefix);
      this.htmlListIndent = this.listIndent;
      this.htmlListInQuote = this.listInQuote;
      this.inParagraph = false;
      return;
    }
    const start = matchFence(text, this.listIndent + 3, true);
    if (start) {
      this.clampListIndent(list, spaces, wasPara);
      this.prefix = prefix;
      this.indent = start[1];
      this.open = start[2];
      this.quoteRe = quotePattern(prefix);
      this.inParagraph = false;
      return;
    }
    const nextPara = isParagraphLine(body, {
      spaces, listIndent: this.listIndent, wasPara,
    });
    const dedented = text.trim() && list === -1 && spaces < this.listIndent;
    if (dedented && !(wasPara && nextPara)) {
      this.listIndent = 0;
      this.listInQuote = false;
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
  return raw
    .replace(PARTIAL_FENCE_RE, '$1')
    .replace(PENDING_TABLE_RE, '$1');
}
