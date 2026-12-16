import { isPreviewablePath } from './file_kinds.js';
import { highlightCode, loadLanguage } from './highlight.js';
import { icon } from './icons.js';

const MAX_DOM_LINES = 1000;
const HIGHLIGHT_CHUNK = 150;
const QUOTE_MAX_LINES = 120;
const QUOTE_MAX_BYTES = 8192;

const EXT_LANG = Object.freeze({
  '.py': 'python', '.go': 'go', '.js': 'javascript', '.mjs': 'javascript',
  '.cjs': 'javascript', '.jsx': 'javascript', '.ts': 'typescript',
  '.tsx': 'typescript', '.json': 'json', '.md': 'markdown', '.sh': 'bash',
  '.bash': 'bash', '.zsh': 'bash', '.rs': 'rust', '.sql': 'sql',
  '.yaml': 'yaml', '.yml': 'yaml', '.toml': 'ini', '.ini': 'ini',
  '.css': 'css', '.html': 'xml', '.htm': 'xml', '.xml': 'xml',
  '.svg': 'xml', '.markdown': 'markdown', '.mmd': 'plaintext',
  '.mermaid': 'plaintext', '.diff': 'diff', '.patch': 'diff', '.vue': 'xml',
});

export function extToLang(path) {
  const name = String(path || '');
  const dot = name.lastIndexOf('.');
  return dot >= 0 ? EXT_LANG[name.slice(dot).toLowerCase()] || 'plaintext' : 'plaintext';
}

export function formatPathRef(path, start, end = 0) {
  const a = Math.max(1, Number(start) || 1);
  const b = Math.max(1, Number(end) || a);
  const lo = Math.min(a, b);
  const hi = Math.max(a, b);
  return '`' + path + (hi > lo ? '#L' + lo + '-L' + hi : '#L' + lo) + '`';
}

function clampInt(val, lo, hi) {
  return Math.max(lo, Math.min(hi, val));
}

export class CodeViewerController {
  constructor(
    doc,
    root,
    { api, onQuote, onSendToAgent, onPreviewPath, onBindWorkspace, onOpenDiff } = {},
  ) {
    this.onPreviewPath = onPreviewPath;
    this.onBindWorkspace = onBindWorkspace;
    this.onOpenDiff = onOpenDiff;
    this.doc = doc;
    this.root = root;
    this.api = api;
    this.onQuote = onQuote;
    this.onSendToAgent = onSendToAgent;
    this.state = null;
    this._gen = 0;
    this._winStart = 0;
    this._dragging = false;
    this._loadingMore = false;
    this._stale = false;
    this._lastInteractAt = 0;
    this._bindEvents();
  }

  clear() {
    this._gen += 1;
    this.state = null;
    this._stale = false;
    if (this.root) {
      this.root.replaceChildren();
    }
  }

  async openPath(path, { line = 1, endLine = 0, expect = '', target: reqTarget = '' } = {}) {
    const gen = ++this._gen;
    reqTarget = String(reqTarget || '').trim();
    this._winStart = 0;
    this._stale = false;
    this._notice = '';
    this._renderStatus('正在打开 ' + path + '…');
    const wanted = Math.max(1, Math.trunc(Number(line) || 1));
    let fetchOffset = wanted > 500 ? Math.max(1, wanted - 100) : 1;
    let data = await this.api?.file(path, {
      offset: fetchOffset,
      limit: 500,
      target: reqTarget,
    });
    if (gen !== this._gen) {
      return;
    }
    if (data?.error === 'binary_file' && isPreviewablePath(path)) {
      this.state = null;
      this._renderStatus('已切换到预览面板查看 ' + path);
      this.onPreviewPath?.(path, reqTarget ? { target: reqTarget } : {});
      return;
    }
    if (!data || data.available === false || data.error) {
      if (!data?.available && !data?.error) {
        this._renderUnbound();
        return;
      }
      const msg = !data?.available && data?.reason && !data?.error
        ? '当前会话未绑定可浏览的工作区。'
        : '无法读取该文件（可能不存在、为二进制文件、超过 2 MiB 或属于受保护路径）。';
      this._renderStatus(msg);
      return;
    }

    const total = Math.max(1, Number(data.total_lines) || 0);
    const locate = (winData) => {
      const firstLoaded = Number(winData.offset) || fetchOffset;
      const loadedLines = winData.lines || [];
      if (line && wanted > total) {
        this._notice =
          '引用的第 ' + String(wanted) + ' 行已超出当前文件范围（共 ' + String(total) + ' 行），已打开文件供查看。';
        return { target: 1, targetEnd: 1, confirmed: false };
      }
      const needle = String(expect || '').trim();
      if (needle) {
        let found = 0;
        for (let delta = 0; delta <= 5 && !found; delta++) {
          const steps = delta === 0 ? [0] : [-delta, delta];
          for (const d of steps) {
            const cand = wanted + d;
            const idx = cand - firstLoaded;
            if (
              cand >= 1 &&
              idx >= 0 &&
              idx < loadedLines.length &&
              String(loadedLines[idx] || '').trim() === needle
            ) {
              found = cand;
              break;
            }
          }
        }
        if (!found) {
          this._notice = '该处改动位置可能已随后续编辑变化，无法确认原行号，已打开文件供查看。';
          return { target: 1, targetEnd: 1, confirmed: false };
        }
        const shift = found - wanted;
        return {
          target: found,
          targetEnd: endLine ? clampInt(Number(endLine) + shift, found, total) : found,
          confirmed: true,
        };
      }
      const target = clampInt(wanted, 1, total);
      return {
        target,
        targetEnd: endLine
          ? clampInt(Number(endLine), target, Math.max(target, total))
          : target,
        confirmed: true,
      };
    };

    let { target, targetEnd, confirmed } = locate(data);
    if (!confirmed && fetchOffset > 1) {
      const firstScreen = await this.api.file(path, {
        offset: 1,
        limit: 500,
        target: reqTarget,
      });
      if (gen !== this._gen) {
        return;
      }
      if (firstScreen && !firstScreen.error && firstScreen.available !== false) {
        data = firstScreen;
        fetchOffset = 1;
      }
      target = 1;
      targetEnd = 1;
    }
    const actualOffset = Number(data.offset) || fetchOffset;
    this.state = {
      kind: 'file',
      path,
      target: reqTarget,
      firstLine: actualOffset,
      lang: data.lang || extToLang(path),
      lines: data.lines || [],
      totalLines: Number(data.total_lines) || 0,
      nextOffset: data.next_offset || null,
      truncated: Boolean(data.truncated),
      selStart: Math.min(target, targetEnd),
      selEnd: Math.max(target, targetEnd),
      isSnippet: false,
    };
    const relTarget = Math.max(1, target - actualOffset + 1);
    if (relTarget > MAX_DOM_LINES) {
      this._winStart = Math.floor((relTarget - 1) / MAX_DOM_LINES) * MAX_DOM_LINES;
    }
    this._render(gen, confirmed ? target : 0);
  }

  openSnippet({ name = 'snippet.txt', lang = '', text = '' } = {}) {
    const gen = ++this._gen;
    this._winStart = 0;
    const lines = String(text || '').split('\n');
    this.state = {
      kind: 'snippet',
      path: name,
      firstLine: 1,
      lang: lang || extToLang(name),
      lines,
      totalLines: lines.length,
      nextOffset: null,
      truncated: false,
      selStart: 1,
      selEnd: 1,
      isSnippet: true,
    };
    this._render(gen, 1);
  }

  _renderStatus(text) {
    if (!this.root) {
      return;
    }
    const box = this.doc.createElement('div');
    box.className = 'ws-empty cv-status';
    box.textContent = text;
    this.root.replaceChildren(box);
  }

  _renderUnbound() {
    if (!this.root) {
      return;
    }
    const box = this.doc.createElement('div');
    box.className = 'ws-empty cv-status';
    box.textContent = '当前会话未绑定可浏览的工作区。';
    if (this.onBindWorkspace) {
      const btn = this._makeButton(
        'btn subtle sm cv-bind-btn', '选择工作区', 'data-cv-bind-ws',
      );
      box.appendChild(btn);
    }
    this.root.replaceChildren(box);
  }

  isUserReading() {
    return this._dragging || Date.now() - this._lastInteractAt < 5000;
  }

  markExternalChange(path) {
    if (!this.state || this.state.isSnippet || this.state.path !== path) {
      return false;
    }
    this._stale = true;
    if (!this.isUserReading()) {
      void this.reloadActive({ preserveView: true });
      return true;
    }
    this._syncStaleBar();
    return false;
  }

  _syncStaleBar() {
    let bar = this.root?.querySelector?.('.cv-update-bar') || null;
    if (!this._stale) {
      bar?.remove?.();
      return;
    }
    if (!bar && this.root) {
      bar = this.doc.createElement('div');
      bar.className = 'cv-update-bar';
      const label = this.doc.createElement('span');
      label.textContent = '文件已被分身更新';
      bar.append(
        label,
        this._makeButton('btn subtle sm', '重新加载', 'data-cv-reload'),
      );
      if (this.onOpenDiff) {
        bar.appendChild(
          this._makeButton('btn subtle sm', '看 diff', 'data-cv-diff'),
        );
      }
      const head = this.root.querySelector?.('.cv-head');
      if (head?.nextSibling) {
        this.root.insertBefore(bar, head.nextSibling);
      } else if (this.root.children?.length) {
        this.root.insertBefore(bar, this.root.children[1] || null);
      } else {
        this.root.appendChild(bar);
      }
    }
  }

  async reloadActive({ preserveView = true } = {}) {
    const st = this.state;
    if (!st || st.isSnippet || !this.api?.file) {
      return;
    }
    const gen = ++this._gen;
    const path = st.path;
    const prevWin = this._winStart;
    const prevScroll = preserveView ? this._bodyScroll() : 0;
    const anchorLine = preserveView ? st.selStart || st.firstLine || 1 : 1;
    const fetchOffset = st.firstLine > 0 ? st.firstLine : 1;
    const loadedCount = Math.max(1, st.lines.length || 500);
    const chunks = [];
    let data = null;
    let lastPart = null;
    for (let got = 0; got < loadedCount; got += 500) {
      const part = await this.api.file(path, {
        offset: fetchOffset + got,
        limit: Math.min(500, loadedCount - got),
        refresh: true,
        target: st.target || '',
      });
      if (gen !== this._gen) {
        return;
      }
      if (!part || part.available === false || part.error) {
        if (got === 0) {
          return;
        }
        break;
      }
      if (!data) {
        data = part;
      }
      lastPart = part;
      chunks.push(...(part.lines || []));
      if (!part.next_offset || !(part.lines || []).length) {
        break;
      }
    }
    if (gen !== this._gen || !data || !lastPart) {
      return;
    }
    data = { ...lastPart, offset: fetchOffset, lines: chunks };
    const total = Number(data.total_lines) || 0;
    const target = clampInt(anchorLine, 1, Math.max(1, total));
    const endLine = st.selEnd > st.selStart
      ? clampInt(st.selEnd, target, Math.max(target, total))
      : target;
    this.state = {
      ...st,
      firstLine: Number(data.offset) || fetchOffset,
      lines: data.lines || [],
      totalLines: total,
      nextOffset: data.next_offset || null,
      truncated: Boolean(data.truncated),
      selStart: target,
      selEnd: endLine,
    };
    this._winStart = prevWin;
    this._stale = false;
    this._notice = '';
    this._render(gen, 0, { keepScroll: prevScroll });
  }

  _makeButton(cls, label, attr, iconName = '') {
    const btn = this.doc.createElement('button');
    btn.type = 'button';
    btn.className = cls;
    btn.setAttribute(attr, '');
    if (iconName) {
      const ic = this.doc.createElement('span');
      ic.innerHTML = icon(iconName);
      const span = this.doc.createElement('span');
      span.textContent = label;
      btn.append(ic, span);
    } else {
      btn.textContent = label;
    }
    return btn;
  }

  _bodyScroll() {
    return this.root?.querySelector?.('.cv-body')?.scrollTop || 0;
  }

  _restoreBodyScroll(top) {
    const body = this.root?.querySelector?.('.cv-body');
    if (body && top > 0) {
      body.scrollTop = top;
    }
  }

  async _loadPreviousWindow() {
    const st = this.state;
    const first = Number(st?.firstLine) || 1;
    if (!st || st.isSnippet || first <= 1 || this._loadingMore) {
      return;
    }
    const gen = this._gen;
    const newOffset = Math.max(1, first - 500);
    const limit = first - newOffset;
    const anchorLine = this._winStart + first;
    this._loadingMore = true;
    const data = await this.api?.file(st.path, { offset: newOffset, limit });
    this._loadingMore = false;
    if (gen !== this._gen || !this.state || !data?.lines?.length) {
      return;
    }
    st.lines = [...data.lines, ...st.lines];
    st.firstLine = Number(data.offset) || newOffset;
    const shift = data.lines.length;
    this._winStart += shift;
    this._render(gen, Math.min(anchorLine, st.firstLine + this._winStart));
  }

  _render(gen, scrollToLine = 0, { keepScroll = 0 } = {}) {
    const st = this.state;
    if (!st || !this.root || gen !== this._gen) {
      return;
    }
    const frag = this.doc.createDocumentFragment
      ? this.doc.createDocumentFragment()
      : this.doc.createElement('div');

    const head = this.doc.createElement('div');
    head.className = 'cv-head';
    const pathEl = this.doc.createElement('div');
    pathEl.className = 'cv-path';
    pathEl.title = st.path;
    pathEl.textContent = st.path;
    const meta = this.doc.createElement('span');
    meta.className = 'cv-meta';
    meta.textContent = st.totalLines + ' 行';
    const quoteTop = this._makeButton('btn subtle sm', '引用', 'data-cv-quote');
    head.append(pathEl, meta);
    if (!st.isSnippet && isPreviewablePath(st.path) && this.onPreviewPath) {
      head.appendChild(
        this._makeButton('btn subtle sm', '预览', 'data-cv-preview'),
      );
    }
    head.appendChild(quoteTop);
    frag.appendChild(head);
    if (this._notice) {
      const nbar = this.doc.createElement('div');
      nbar.className = 'cv-update-bar cv-notice-bar';
      nbar.textContent = this._notice;
      frag.appendChild(nbar);
    }
    if (this._stale) {
      const ubar = this.doc.createElement('div');
      ubar.className = 'cv-update-bar';
      const lbl = this.doc.createElement('span');
      lbl.textContent = '文件已被分身更新';
      ubar.append(
        lbl,
        this._makeButton('btn subtle sm', '重新加载', 'data-cv-reload'),
      );
      if (this.onOpenDiff) {
        ubar.appendChild(
          this._makeButton('btn subtle sm', '看 diff', 'data-cv-diff'),
        );
      }
      frag.appendChild(ubar);
    }

    const bar = this.doc.createElement('div');
    bar.className = 'cv-sel-bar';
    const lo = Math.min(st.selStart, st.selEnd);
    const hi = Math.max(st.selStart, st.selEnd);
    const range = this.doc.createElement('span');
    range.className = 'cv-sel-range';
    range.textContent = hi > lo ? 'L' + lo + '–L' + hi : 'L' + lo;
    const quoteBtn = this._makeButton(
      'btn subtle sm', '引用到输入框', 'data-cv-quote',
    );
    const sendBtn = this._makeButton(
      'btn subtle sm', '发代码给 Agent', 'data-cv-send',
    );
    bar.append(range, quoteBtn, sendBtn);
    frag.appendChild(bar);

    const firstLine = st.firstLine || 1;
    if (!st.isSnippet && firstLine > 1) {
      const prevWin = this._makeButton(
        'btn subtle sm cv-prev-window',
        '加载前面内容（当前从第 ' + firstLine + ' 行起）',
        'data-cv-prev-window',
      );
      frag.appendChild(prevWin);
    }
    if (this._winStart > 0) {
      const prev = this._makeButton(
        'cv-page-btn', '上一段（' + (firstLine + this._winStart) + ' 行起）', 'data-cv-prev',
      );
      frag.appendChild(prev);
    }

    const body = this.doc.createElement('div');
    body.className = 'cv-body';
    body.setAttribute('role', 'listbox');
    body.setAttribute('aria-label', st.path + ' 代码行');
    const endIdx = Math.min(st.lines.length, this._winStart + MAX_DOM_LINES);
    for (let i = this._winStart; i < endIdx; i++) {
      const lineNo = firstLine + i;
      const row = this.doc.createElement('div');
      row.className = 'cv-line';
      if (lineNo >= lo && lineNo <= hi) {
        row.classList.add('is-selected');
      }
      row.setAttribute('data-line', String(lineNo));
      row.setAttribute('role', 'option');
      row.setAttribute(
        'aria-selected', lineNo >= lo && lineNo <= hi ? 'true' : 'false',
      );
      const ln = this.doc.createElement('span');
      ln.className = 'cv-ln';
      ln.textContent = String(lineNo);
      const code = this.doc.createElement('code');
      code.className = 'cv-code';
      code.textContent = st.lines[i];
      row.append(ln, code);
      body.appendChild(row);
    }
    if (!st.lines.length) {
      const empty = this.doc.createElement('div');
      empty.className = 'ws-empty';
      empty.textContent = '（空文件）';
      body.appendChild(empty);
    }
    frag.appendChild(body);

    if (endIdx < st.lines.length) {
      const next = this._makeButton(
        'cv-page-btn', '下一段（' + (firstLine + endIdx) + ' 行起）', 'data-cv-next',
      );
      frag.appendChild(next);
    }
    const foot = this.doc.createElement('div');
    foot.className = 'cv-foot';
    if (st.truncated && st.nextOffset) {
      const more = this._makeButton(
        'btn subtle sm cv-more',
        this._loadingMore
          ? '加载中…'
          : '加载更多（已加载 ' + st.lines.length + '/' + st.totalLines + ' 行）',
        'data-cv-more',
      );
      foot.appendChild(more);
      if (!st.isSnippet && firstLine > 1) {
        const rangeNote = this.doc.createElement('span');
        rangeNote.className = 'cv-done muted';
        rangeNote.textContent =
          '已显示第 ' + firstLine + '–' + (firstLine + st.lines.length - 1) + ' 行（共 ' + st.totalLines + ' 行）';
        foot.appendChild(rangeNote);
      }
    } else if (st.totalLines > 0) {
      const done = this.doc.createElement('span');
      done.className = 'cv-done muted';
      const lastLoaded = firstLine + st.lines.length - 1;
      done.textContent =
        !st.isSnippet && (firstLine > 1 || lastLoaded < st.totalLines)
          ? '已显示第 ' + firstLine + '–' + lastLoaded + ' 行（共 ' + st.totalLines + ' 行）'
          : '已显示全部 ' + st.totalLines + ' 行';
      foot.appendChild(done);
    }
    frag.appendChild(foot);
    this.root.replaceChildren(frag);

    if (scrollToLine > 0) {
      const row = this._rowAt(scrollToLine);
      row?.scrollIntoView?.({ block: 'center' });
    } else if (keepScroll > 0) {
      this._restoreBodyScroll(keepScroll);
    }
    void this._highlightAsync(gen);
  }

  _rowAt(lineNo) {
    const rows = this.root?.querySelectorAll?.('.cv-line') || [];
    for (const row of rows) {
      if (Number(row.getAttribute('data-line')) === lineNo) {
        return row;
      }
    }
    return null;
  }

  async _highlightAsync(gen) {
    const st = this.state;
    if (!st || st.lang === 'plaintext') {
      return;
    }
    const lang = await loadLanguage(st.lang);
    if (gen !== this._gen || !this.state) {
      return;
    }
    const startIdx = this._winStart;
    const endIdx = Math.min(st.lines.length, startIdx + MAX_DOM_LINES);
    const raf = globalThis.requestAnimationFrame || ((fn) => fn());
    for (let base = startIdx; base < endIdx; base += HIGHLIGHT_CHUNK) {
      await new Promise((resolve) => raf(resolve));
      if (gen !== this._gen || !this.state) {
        return;
      }
      const stop = Math.min(endIdx, base + HIGHLIGHT_CHUNK);
      for (let i = base; i < stop; i++) {
        const row = this._rowAt((st.firstLine || 1) + i);
        const code = row?.querySelector?.('.cv-code');
        if (code) {
          code.innerHTML = highlightCode(st.lines[i], lang);
        }
      }
    }
  }

  _setSelection(a, b) {
    const st = this.state;
    if (!st) {
      return;
    }
    st.selStart = Math.min(a, b);
    st.selEnd = Math.max(a, b);
    const rows = this.root?.querySelectorAll?.('.cv-line') || [];
    for (const row of rows) {
      const ln = Number(row.getAttribute('data-line'));
      const on = ln >= st.selStart && ln <= st.selEnd;
      row.classList.toggle('is-selected', on);
      row.setAttribute('aria-selected', on ? 'true' : 'false');
    }
    const label = this.root?.querySelector?.('.cv-sel-range');
    if (label) {
      label.textContent =
        st.selEnd > st.selStart
          ? 'L' + st.selStart + '–L' + st.selEnd
          : 'L' + st.selStart;
    }
  }

  _selectedSnippet() {
    const st = this.state;
    if (!st) {
      return '';
    }
    const first = st.firstLine || 1;
    const lo = Math.max(first, Math.min(st.selStart, st.selEnd));
    const hi = Math.min(
      first + st.lines.length - 1, Math.max(st.selStart, st.selEnd),
    );
    const picked = st.lines.slice(lo - first, hi - first + 1).slice(0, QUOTE_MAX_LINES);
    let out = '';
    for (const line of picked) {
      if (out.length + line.length + 1 > QUOTE_MAX_BYTES) {
        break;
      }
      out += (out ? '\n' : '') + line;
    }
    return out;
  }

  async _loadMore() {
    const st = this.state;
    if (!st || !st.nextOffset || this._loadingMore) {
      return;
    }
    const gen = this._gen;
    const prevScroll = this._bodyScroll();
    this._loadingMore = true;
    const data = await this.api?.file(st.path, {
      offset: st.nextOffset,
      limit: 500,
    });
    this._loadingMore = false;
    if (gen !== this._gen || !this.state || !data?.lines) {
      return;
    }
    st.lines = st.lines.concat(data.lines);
    st.nextOffset = data.next_offset || null;
    st.truncated = Boolean(data.truncated);
    this._render(gen, 0, { keepScroll: prevScroll });
  }

  _bindEvents() {
    if (!this.root?.addEventListener) {
      return;
    }
    this.root.addEventListener('scroll', (ev) => {
      if (ev.target?.classList?.contains?.('cv-body')) {
        this._lastInteractAt = Date.now();
      }
    }, true);
    this.root.addEventListener('click', (ev) => {
      const target = ev.target;
      if (target?.closest?.('[data-cv-bind-ws]')) {
        this.onBindWorkspace?.();
        return;
      }
      if (target?.closest?.('[data-cv-reload]')) {
        void this.reloadActive({ preserveView: true });
        return;
      }
      if (target?.closest?.('[data-cv-diff]')) {
        if (this.state?.path) {
          this.onOpenDiff?.(this.state.path);
        }
        return;
      }
      if (target?.closest?.('[data-cv-preview]')) {
        if (this.state?.path) {
          const st = this.state;
          this.onPreviewPath?.(st.path, st.target ? { target: st.target } : {});
        }
        return;
      }
      if (target?.closest?.('[data-cv-quote]')) {
        const st = this.state;
        if (st) {
          this.onQuote?.(formatPathRef(st.path, st.selStart, st.selEnd));
        }
        return;
      }
      if (target?.closest?.('[data-cv-send]')) {
        const st = this.state;
        if (st) {
          const ref = formatPathRef(st.path, st.selStart, st.selEnd);
          const code = this._selectedSnippet();
          const msg =
            '请看下 ' + ref + '：\n```' + st.lang + '\n' + code + '\n```';
          this.onSendToAgent?.(msg);
        }
        return;
      }
      if (target?.closest?.('[data-cv-prev-window]')) {
        void this._loadPreviousWindow();
        return;
      }
      if (target?.closest?.('[data-cv-more]')) {
        void this._loadMore();
        return;
      }
      if (target?.closest?.('[data-cv-prev]')) {
        this._winStart = Math.max(0, this._winStart - MAX_DOM_LINES);
        this._render(this._gen);
        return;
      }
      if (target?.closest?.('[data-cv-next]')) {
        this._winStart += MAX_DOM_LINES;
        this._render(this._gen);
        return;
      }
      const row = target?.closest?.('.cv-line');
      const ln = Number(row?.getAttribute?.('data-line') || 0);
      if (ln && this.state) {
        this._lastInteractAt = Date.now();
        if (ev.shiftKey) {
          this._setSelection(this.state.selStart, ln);
        } else {
          this._setSelection(ln, ln);
        }
      }
    });
    this.root.addEventListener('pointerdown', (ev) => {
      const gutter = ev.target?.closest?.('.cv-ln');
      const row = gutter?.parentNode;
      const ln = Number(row?.getAttribute?.('data-line') || 0);
      if (!ln || !this.state) {
        return;
      }
      this._dragging = true;
      this._dragAnchor = ln;
      this._setSelection(ln, ln);
      // Do not capture the pointer on the gutter: capturing retargets every
      // pointermove to the first row and breaks multi-line drag selection.
    });
    this.root.addEventListener('pointermove', (ev) => {
      if (!this._dragging) {
        return;
      }
      const hit =
        typeof ev.clientX === 'number' && typeof ev.clientY === 'number'
          ? this.doc.elementFromPoint?.(ev.clientX, ev.clientY)
          : null;
      const row =
        hit?.closest?.('.cv-line') || ev.target?.closest?.('.cv-line');
      const ln = Number(row?.getAttribute?.('data-line') || 0);
      if (ln) {
        this._setSelection(this._dragAnchor, ln);
      }
    });
    const endDrag = () => {
      this._dragging = false;
    };
    this.root.addEventListener('pointerup', endDrag);
    this.root.addEventListener('pointercancel', endDrag);
  }
}
