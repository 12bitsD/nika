const FENCE_LINE_RE = /^([ \t]*)(`{3,}|~{3,})(.*)$/;
export const LIST_MARKER_RE = /^( {0,3})((?:[*+-]|\d{1,9}[.)]))([ \t]+)/;
export const CONTAINER_PREFIX_RE =
  /^(?: {0,3}(?:(?:[*+-]|\d{1,9}[.)])[ \t]+|>[ \t]?))+/;
export const LEADING_QUOTES_RE = /^(?: {0,3}>[ \t]?)+/;
const THEMATIC_BREAK_RE =
  /^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})[ \t]*$/;
const SETEXT_RE = /^ {0,3}(?:=+[ \t]*|-+[ \t]*)$/;
const HTML_BLOCK_TAGS =
  'address|article|aside|base|blockquote|body|caption|center|col|colgroup|' +
  'dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|' +
  'h[1-6]|head|header|hr|html|iframe|legend|li|link|main|menu|nav|ol|p|' +
  'search|section|summary|table|tbody|td|tfoot|th|thead|title|tr|track|ul';

export const RAW_HTML_OPEN_RE = /^ {0,3}<(pre|script|style|textarea)\b/i;
export const HTML_BLOCK_OPEN_RE = new RegExp(
  `^ {0,3}</?(?:${HTML_BLOCK_TAGS})(?:\\s|/?>|$)`,
  'i',
);
export const HTML_TYPE7_RE = new RegExp(
  '^ {0,3}</?[A-Za-z][A-Za-z0-9-]*' +
    '(?:\\s+[A-Za-z_:][\\w.:-]*' +
    '(?:\\s*=\\s*(?:[^\\s"\'=<>`]+|\'[^\']*\'|"[^"]*"))?)*' +
    '\\s*/?>[ \\t]*$',
);

export function stripQuotes(line) {
  return line.replace(LEADING_QUOTES_RE, '');
}

export function leadingQuoteDepth(line) {
  const m = line.match(LEADING_QUOTES_RE);
  return m ? (m[0].match(/>/g) || []).length : 0;
}

export function prefixQuoteDepth(prefix) {
  return (prefix.match(/>/g) || []).length;
}

export function nestedQuoteColumn(line, outerDepth) {
  const m = line.match(LEADING_QUOTES_RE);
  if (!m) {
    return -1;
  }
  let seen = 0;
  for (let i = 0; i < m[0].length; i += 1) {
    if (m[0][i] === '>') {
      seen += 1;
      if (seen > outerDepth) {
        return i;
      }
    }
  }
  return -1;
}

export function isParagraphLine(body, { spaces, listIndent, wasPara }) {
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

export function advanceColumn(text, col) {
  let next = col;
  for (const ch of text) {
    next += ch === '\t' ? 4 - (next % 4) : 1;
  }
  return next;
}

const PREFIX_TOKEN_RE = / *[*+-][ \t]+| *\d{1,9}[.)][ \t]+| *>[ \t]?/g;
function expandQuoteChain(line) {
  let pos = 0;
  let col = 0;
  let markerSpace = 0;
  let depth = 0;
  let firstCol = 0;
  let head = '';
  while (pos < line.length) {
    let cur = pos;
    let nextCol = col;
    while (line[cur] === ' ' || line[cur] === '\t') {
      nextCol = advanceColumn(line[cur], nextCol);
      cur += 1;
    }
    const gap = nextCol - (depth ? markerSpace : 0);
    if (line[cur] !== '>' || gap > 3) {
      break;
    }
    if (!depth) {
      firstCol = nextCol;
    }
    head += ' '.repeat(nextCol - col) + '>';
    depth += 1;
    pos = cur + 1;
    col = nextCol + 1;
    markerSpace = /[ \t]/.test(line[pos] || '') ? col + 1 : col;
  }
  return { depth, pos, col, firstCol, head };
}

export function expandQuoteTab(line, listIndent, listDepth) {
  const chain = expandQuoteChain(line);
  if (!chain.depth) {
    return line;
  }
  const ws = line.slice(chain.pos).match(/^[ \t]*/)[0];
  if (!ws.includes('\t') && chain.head === line.slice(0, chain.pos)) {
    return line;
  }
  const tail = line.slice(chain.pos + ws.length);
  const ownsList =
    listIndent > 0 &&
    (chain.firstCol >= listIndent || chain.depth === listDepth);
  const maxContent = ownsList ? listIndent + 3 : Infinity;
  const rawContent = Math.max(0, advanceColumn(ws, chain.col) - chain.col - 1);
  const gap = ws ? 1 + Math.min(rawContent, maxContent) : 0;
  return chain.head + ' '.repeat(gap) + tail;
}

function expandLeadingTabs(text) {
  const ws = text.match(/^[ \t]*/)[0];
  const spaces = advanceColumn(ws, 0);
  return { spaces, text: ' '.repeat(spaces) + text.slice(ws.length) };
}

function markerIndent(mark, ws, markerCol) {
  const after = markerCol + mark.length;
  const width = advanceColumn(ws, after) - after;
  return after + (width > 4 ? 1 : width);
}

function listTokenParts(tok) {
  return tok.match(/^( *)([*+-]|\d{1,9}[.)])([ \t]+)$/);
}

function stripContainerPrefix(rest) {
  const m = rest.match(CONTAINER_PREFIX_RE);
  if (!m) {
    return rest;
  }
  const tokens = m[0].match(PREFIX_TOKEN_RE) || [];
  let cut = 0;
  for (const tok of tokens) {
    const tm = listTokenParts(tok);
    if (!tm) {
      cut += tok.length;
      continue;
    }
    const after = tm[1].length + tm[2].length;
    const wide = advanceColumn(tm[3], after) - after > 4;
    cut += wide ? after + 1 : tok.length;
  }
  return rest.slice(cut);
}

export function splitContainerLine(line, listIndent) {
  const m = line.match(/^([ \t]+)>/);
  const lead = m ? advanceColumn(m[1], 0) : 0;
  const nested = lead > 3 && lead <= listIndent + 3;
  const rest = nested ? line.slice(m[1].length) : line;
  const pad = nested ? ' '.repeat(lead) : '';
  const prefix = pad + containerCloserPrefix(rest);
  const expanded = expandLeadingTabs(stripContainerPrefix(rest));
  const body = expanded.text.slice(Math.min(listIndent, expanded.spaces));
  return { prefix, text: expanded.text, spaces: expanded.spaces, body };
}

export function containerCloserPrefix(line) {
  const m = line.match(CONTAINER_PREFIX_RE);
  if (!m) {
    return '';
  }
  const tokens = m[0].match(PREFIX_TOKEN_RE) || [];
  let out = '';
  let col = 0;
  for (const tok of tokens) {
    if (tok.includes('>')) {
      out += tok;
      col += tok.length;
      continue;
    }
    const tm = listTokenParts(tok);
    const next = tm
      ? markerIndent(tm[2], tm[3], col + tm[1].length)
      : advanceColumn(tok, col);
    out += ' '.repeat(next - col);
    col = next;
  }
  return out;
}

export function htmlDelimiterStart(body) {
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

export function listMarkerSpan(line) {
  const m = stripQuotes(line).match(LIST_MARKER_RE);
  if (!m) {
    return null;
  }
  const markerCol = m[1].length;
  const after = markerCol + m[2].length;
  return {
    markerCol,
    indent: markerIndent(m[2], m[3], markerCol),
    widePadding: advanceColumn(m[3], after) - after > 4,
  };
}

export function canListInterruptParagraph(line) {
  const rest = stripQuotes(line).replace(/^ {0,3}/, '');
  return /^(?:[*+-]|0{0,8}1[.)])[ \t]+\S/.test(rest);
}

export function quotePattern(closerPrefix, base, outerDepth = 0) {
  const idx = closerPrefix.lastIndexOf('>');
  if (idx === -1) {
    return null;
  }
  const total = (closerPrefix.match(/>/g) || []).length;
  const inner = Math.max(0, total - outerDepth);
  if (inner === 0 || base === 0) {
    const mid = ' {0,4}>'.repeat(Math.max(0, total - 1));
    return new RegExp(`^ {0,3}>${mid}[ \\t]?`);
  }
  const outer = ' {0,4}>'.repeat(Math.max(0, outerDepth - 1));
  const lead = outerDepth > 0 ? `^ {0,3}>${outer}` : '^';
  const tail = ' {0,4}>'.repeat(inner - 1);
  return new RegExp(`${lead} {${base},${base + 3}}>${tail}[ \\t]?`);
}

export function matchFence(line, maxIndent, opening) {
  const m = line.match(FENCE_LINE_RE);
  if (!m || advanceColumn(m[1], 0) > maxIndent) {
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
