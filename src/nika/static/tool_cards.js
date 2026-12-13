import { parseUnifiedDiff } from './changes_panel.js';
import { copyText } from './controls.js';
import { highlightCode, loadLanguage } from './highlight.js';
import { extractToolFileRefs } from './workspace_activity.js';

function hunkTargets(diffText) {
  const hunks = parseUnifiedDiff(String(diffText || ''));
  const out = [];
  for (const h of hunks) {
    const line = Math.max(1, Number(h.newStart) || 1);
    let lastNew = line;
    let anchor = '';
    let span = 0;
    for (const r of h.rows || []) {
      if (r.type === 'meta') continue;
      if (r.newLn) lastNew = r.newLn;
      if (!anchor && (r.type === 'add' || r.type === 'ctx') && String(r.text || '').trim()) {
        anchor = String(r.text || '').trim().slice(0, 200);
      }
    }
    const added = (h.rows || []).filter((r) => r.type === 'add').length;
    span = Math.max(0, added - 1);
    out.push({ line, endLine: line + span, expect: anchor, lastNew });
  }
  return out;
}

function stripTicks(text) {
  const s = String(text || '');
  if (s.length >= 2 && s.startsWith('`') && s.endsWith('`')) {
    return s.slice(1, -1);
  }
  return s;
}

function formatSeconds(ms) {
  if (ms == null || Number.isNaN(Number(ms))) {
    return '';
  }
  return '(' + (Math.max(0.1, Number(ms) / 1000)).toFixed(1) + 's)';
}

function makeEl(doc, tag, className, text) {
  const el = doc.createElement(tag);
  if (className) {
    el.className = className;
  }
  if (text !== undefined && text !== null) {
    el.textContent = String(text);
  }
  return el;
}

function makeSection(doc, label, copyValue, card) {
  const section = makeEl(doc, 'div', 'tool-card-section');
  const bar = makeEl(doc, 'div', 'tool-card-sec-head');
  bar.appendChild(makeEl(doc, 'span', 'tool-card-sec-label', label));
  if (copyValue !== null) {
    const btn = makeEl(doc, 'button', 'tool-copy-btn', '复制');
    btn.type = 'button';
    btn.onclick = () => void copyText(doc, copyValue(), btn);
    bar.appendChild(btn);
  }
  const pre = makeEl(doc, 'pre', 'tool-card-pre');
  section.append(bar, pre);
  return { section, pre };
}

export class ToolCard {
  constructor(doc) {
    this.doc = doc;
    this.data = {};
    this.open = false;
    this.userToggled = false;
    this.bodyBuilt = false;
    this.settledBodyRendered = false;
    this.outPre = null;
    this.filePath = '';

    this.root = makeEl(doc, 'div', 'tool-card');
    this.header = makeEl(doc, 'button', 'tool-card-head');
    this.header.type = 'button';
    this.header.setAttribute('aria-expanded', 'false');
    this.icon = makeEl(doc, 'span', 'tool-card-icon running', '●');
    this.title = makeEl(doc, 'span', 'tool-card-title');
    this.chevron = makeEl(doc, 'span', 'tool-card-chevron', '▸');
    this.header.append(this.icon, this.title, this.chevron);
    this.body = makeEl(doc, 'div', 'tool-card-body hidden');
    this.header.onclick = () => {
      this.userToggled = true;
      this.setOpen(!this.open);
    };
    this.openBtn = makeEl(doc, 'button', 'tool-card-open hidden', '↗');
    this.openBtn.type = 'button';
    this.openBtn.title = '在侧栏查看文件';
    this.openBtn.setAttribute('aria-label', '在侧栏查看文件');
    this.root.append(this.header, this.openBtn, this.body);
  }

  summaryText(tool) {
    if (tool.edit && tool.edit.path) {
      const add = Number(tool.edit.added_lines) || 0;
      const del = Number(tool.edit.removed_lines) || 0;
      const stats = tool.edit.stats_truncated ? '' : ` (+${add} -${del})`;
      return 'edit ' + String(tool.edit.path) + stats;
    }
    const name = String(tool.name || '…');
    const sum = stripTicks(tool.args_summary || '');
    const dur = formatSeconds(tool.duration_ms);
    return [name, sum, dur].filter(Boolean).join(' ');
  }

  isDone() {
    return Boolean(this.data.done || this.data.is_error !== undefined);
  }

  update(tool) {
    const wasDone = this.isDone();
    this.data = { ...this.data, ...tool };
    const done = this.isDone();
    const err = Boolean(this.data.is_error);
    const icon = !done ? '●' : err ? '✗' : '✓';
    if (this.icon.textContent !== icon) {
      this.icon.textContent = icon;
    }
    this.icon.className =
      'tool-card-icon ' + (!done ? 'running' : err ? 'err' : 'ok');
    const label = this.summaryText(this.data);
    if (this.title.textContent !== label) {
      this.title.textContent = label;
    }
    this.root.classList.toggle('is-error', err);
    this.root.classList.toggle('is-running', !done);
    const ref = extractToolFileRefs(this.data).find((r) => r.path);
    this.filePath = ref ? ref.path : '';
    if (ref) {
      const hunks = this.data.edit?.diff ? hunkTargets(this.data.edit.diff) : [];
      const first = hunks[0] || null;
      const line = first ? first.line : ref.line || 1;
      this.root.setAttribute('data-tool-path', ref.path);
      this.openBtn.setAttribute('data-ws-path', ref.path);
      this.openBtn.setAttribute('data-ws-line', String(line));
      if (first && first.endLine > first.line) {
        this.openBtn.setAttribute('data-ws-end-line', String(first.endLine));
      } else {
        this.openBtn.removeAttribute?.('data-ws-end-line');
      }
      if (first?.expect) {
        this.openBtn.setAttribute('data-ws-expect', first.expect);
      } else {
        this.openBtn.removeAttribute?.('data-ws-expect');
      }
      this.openBtn.classList.remove('hidden');
      this.openBtn.title = first
        ? '在侧栏查看 ' + ref.path + ' 第 ' + String(line) + ' 行'
        : '在侧栏查看 ' + ref.path;
    } else {
      this.root.removeAttribute?.('data-tool-path');
      this.openBtn.classList.add('hidden');
    }
    if (err && !this.userToggled && !this.open) {
      this.setOpen(true);
    }
    if (this.bodyBuilt && done && !this.settledBodyRendered) {
      this.settledBodyRendered = true;
      this.fillBody();
    } else if (this.bodyBuilt && !wasDone && done && this.outPre) {
      this.outPre.textContent = String(this.data.output || '');
    }
  }

  setWorkspaceActive(on) {
    const want = Boolean(on && this.filePath);
    if (this.root.classList.contains('is-ws-active') !== want) {
      this.root.classList.toggle('is-ws-active', want);
    }
  }

  setOpen(open) {
    this.open = Boolean(open);
    this.header.setAttribute('aria-expanded', this.open ? 'true' : 'false');
    this.chevron.textContent = this.open ? '▾' : '▸';
    this.root.classList.toggle('open', this.open);
    this.body.classList.toggle('hidden', !this.open);
    if (this.open && !this.bodyBuilt) {
      this.buildBody();
    }
  }

  buildBody() {
    this.bodyBuilt = true;
    this.fillBody();
  }

  fillBody() {
    const doc = this.doc;
    const d = this.data;
    this.body.replaceChildren();
    this.outPre = null;
    let diffShown = false;
    if (d.edit && (d.edit.diff || d.edit.path)) {
      const bar = makeEl(doc, 'div', 'tool-card-sec-head');
      const add = Number(d.edit.added_lines) || 0;
      const del = Number(d.edit.removed_lines) || 0;
      const suffix = d.edit.diff_truncated ? ' (preview truncated)' : '';
      const label = d.edit.stats_truncated
        ? 'Diff (stats truncated)'
        : `Diff (+${add} -${del})${suffix}`;
      bar.appendChild(makeEl(doc, 'span', 'tool-card-sec-label', label));
      const btn = makeEl(doc, 'button', 'tool-copy-btn', '复制 Diff');
      btn.type = 'button';
      const diffText = String(d.edit.diff || '');
      btn.onclick = () => void copyText(doc, diffText, btn);
      bar.appendChild(btn);
      const editPath = String(d.edit.path || this.filePath || '');
      const targets = hunkTargets(diffText).slice(0, 12);
      if (editPath && targets.length) {
        const nav = makeEl(doc, 'span', 'tool-card-hunks');
        for (const t of targets) {
          const link = makeEl(doc, 'button', 'tool-card-hunk-link', 'L' + String(t.line));
          link.type = 'button';
          link.title = '定位到 ' + editPath + ' 第 ' + String(t.line) + ' 行';
          link.setAttribute('data-ws-path', editPath);
          link.setAttribute('data-ws-line', String(t.line));
          if (t.endLine > t.line) {
            link.setAttribute('data-ws-end-line', String(t.endLine));
          }
          if (t.expect) {
            link.setAttribute('data-ws-expect', t.expect);
          }
          nav.appendChild(link);
        }
        bar.insertBefore(nav, btn);
      }
      this.body.appendChild(bar);
      const pre = makeEl(doc, 'pre', 'tool-card-pre tool-diff');
      const code = makeEl(doc, 'code', 'language-diff');
      const paint = () => {
        code.innerHTML = highlightCode(diffText, 'diff');
      };
      paint();
      if (diffText) {
        void loadLanguage('diff').then(paint).catch(() => {});
      }
      pre.appendChild(code);
      this.body.appendChild(pre);
      diffShown = true;
      if (!d.edit.diff_truncated && !d.edit.stats_truncated) {
        this.settledBodyRendered = this.isDone();
        return;
      }
    }
    const argsSec = makeSection(doc, 'Args', () => d.args || '', this);
    argsSec.pre.classList.add('tool-args');
    argsSec.pre.textContent = String(d.args || d.args_summary || '');
    const outSec = makeSection(doc, 'Output', () => d.output || '', this);
    outSec.pre.classList.add('tool-output');
    outSec.pre.textContent = this.isDone()
      ? String(d.output || '')
      : 'Running…';
    this.outPre = outSec.pre;
    if (diffShown) {
      const hint = makeEl(doc, 'div', 'tool-card-sec-label', 'Diff 已截断，以下为完整参数与输出：');
      this.body.appendChild(hint);
    }
    this.body.append(argsSec.section, outSec.section);
    if (d.is_error) {
      this.outPre.scrollTop = this.outPre.scrollHeight || 0;
    }
    this.settledBodyRendered = this.isDone();
  }
}
