import { isPreviewablePath } from './artifact_preview.js';
import { isImeComposing } from './controls.js';
import {
  DiffAnnotationStore,
  annotationId,
  formatAnnotationsDraft,
} from './diff_annotations.js';
import { STORAGE_KEYS, readText, writeText } from './store.js';

const MAX_DIFF_ROWS = 1500;

export function parseUnifiedDiff(patch) {
  const hunks = [];
  let cur = null;
  let oldLn = 0;
  let newLn = 0;
  const lines = String(patch || '').split('\n');
  for (const line of lines) {
    const m = line.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/);
    if (m) {
      oldLn = Number(m[1]);
      newLn = Number(m[2]);
      cur = { header: line, oldStart: oldLn, newStart: newLn, rows: [] };
      hunks.push(cur);
      continue;
    }
    if (!cur) {
      continue;
    }
    if (line.startsWith('+')) {
      cur.rows.push({ type: 'add', oldLn: null, newLn: newLn++, text: line.slice(1) });
    } else if (line.startsWith('-')) {
      cur.rows.push({ type: 'del', oldLn: oldLn++, newLn: null, text: line.slice(1) });
    } else if (line.startsWith(' ')) {
      cur.rows.push({
        type: 'ctx', oldLn: oldLn++, newLn: newLn++, text: line.slice(1),
      });
    } else if (line.startsWith('\\')) {
      cur.rows.push({ type: 'meta', oldLn: null, newLn: null, text: line });
    }
  }
  return hunks;
}

export function pairSideBySide(hunks) {
  const out = [];
  for (const hunk of hunks || []) {
    out.push({ type: 'hunk', left: null, right: null, header: hunk.header });
    const rows = hunk.rows || [];
    let i = 0;
    while (i < rows.length) {
      const row = rows[i];
      if (row.type === 'del') {
        const dels = [];
        const adds = [];
        while (i < rows.length && rows[i].type === 'del') {
          dels.push(rows[i++]);
        }
        while (i < rows.length && rows[i].type === 'add') {
          adds.push(rows[i++]);
        }
        const n = Math.max(dels.length, adds.length);
        for (let k = 0; k < n; k++) {
          const d = dels[k];
          const a = adds[k];
          out.push({
            type: d && a ? 'mod' : d ? 'del' : 'add',
            left: d ? { ln: d.oldLn, text: d.text } : null,
            right: a ? { ln: a.newLn, text: a.text } : null,
          });
        }
        continue;
      }
      if (row.type === 'add') {
        out.push({
          type: 'add', left: null, right: { ln: row.newLn, text: row.text },
        });
      } else if (row.type === 'ctx') {
        out.push({
          type: 'ctx',
          left: { ln: row.oldLn, text: row.text },
          right: { ln: row.newLn, text: row.text },
        });
      }
      i += 1;
    }
  }
  return out;
}

function el(doc, tag, cls, text) {
  const node = doc.createElement(tag);
  if (cls) {
    node.className = cls;
  }
  if (text !== undefined) {
    node.textContent = text;
  }
  return node;
}

function actionBtn(doc, label, attr, value = '') {
  const btn = el(doc, 'button', 'btn subtle sm', label);
  btn.type = 'button';
  btn.setAttribute(attr, value);
  return btn;
}

function branchLabel(status) {
  if (!status?.is_repo) {
    return '';
  }
  const name = status.detached
    ? 'detached @' + String(status.head || '').slice(0, 7)
    : status.branch || 'HEAD';
  const unborn = status.unborn ? 'unborn · ' : '';
  const ab =
    (status.ahead ? ' ↑' + status.ahead : '') +
    (status.behind ? ' ↓' + status.behind : '');
  return unborn + name + ab;
}

export class ChangesPanelController {
  constructor(
    doc,
    root,
    {
      api,
      onOpenFile,
      onPreviewFile,
      onPromptAgent,
      onConfirmRollback,
      onSummary,
      checkPaths,
      onBindWorkspace,
      annotations,
      getScopeKey,
      onSendAnnotations,
    } = {},
  ) {
    this.onPreviewFile = onPreviewFile;
    this.doc = doc;
    this.root = root;
    this.api = api;
    this.onOpenFile = onOpenFile;
    this.onPromptAgent = onPromptAgent;
    this.onConfirmRollback = onConfirmRollback;
    this.onBindWorkspace = onBindWorkspace;
    this.annotations = annotations || new DiffAnnotationStore();
    this.getScopeKey =
      getScopeKey ||
      (() =>
        String(this.api?.threadKey || '') +
        '\0' +
        String(this.api?.browseTarget || ''));
    this.onSendAnnotations = onSendAnnotations;
    this._editingAnnId = '';
    this.onSummary = onSummary;
    this.checkPaths = checkPaths;
    this._secOpen = { touched: true, git: true, log: false };
    this.mode = readText(STORAGE_KEYS.diffMode, 'unified') === 'side'
      ? 'side'
      : 'unified';
    this.status = null;
    this.touched = [];
    this.commits = [];
    this.cardChanges = null;
    this.diffPath = '';
    this.diffScope = '';
    this.diffData = null;
    this._listGen = 0;
    this._diffGen = 0;
    this._touchedSeq = 0;
    this._bind();
  }

  clear() {
    this._listGen += 1;
    this._diffGen += 1;
    this._touchedSeq = 0;
    this.status = null;
    this.touched = [];
    this.commits = [];
    this.cardChanges = null;
    this.diffPath = '';
    this.diffScope = '';
    this.diffData = null;
  }

  async refresh({ force = false } = {}) {
    this._captureActiveDraft();
    const gen = ++this._listGen;
    if (force) {
      this.api?.invalidate();
      this._touchedSeq = 0;
    }
    const afterSeq = this._touchedSeq;
    const isWorktree = Boolean(this.api?.browseTarget) || this._wasWorktree;
    const [status, touched, log, card] = await Promise.all([
      this.api?.gitStatus({ refresh: force }),
      this.api?.touched(afterSeq, this.checkPaths ? this.checkPaths() : []),
      this.api?.gitLog({ limit: 15 }),
      isWorktree && this.api?.gitCard
        ? this.api.gitCard({ refresh: force })
        : Promise.resolve(null),
    ]);
    if (gen !== this._listGen) {
      return;
    }
    this.status = status || { available: false, is_repo: false };
    this._wasWorktree =
      Boolean(this.api?.browseTarget) || card?.browse_target === 'worktree';
    this.cardChanges =
      card?.browse_target === 'worktree' && card?.available !== false
        ? card
        : null;
    this._lastTouched = touched || null;
    const incoming = touched?.files || [];
    if (!afterSeq) {
      this.touched = incoming;
    } else if (incoming.length) {
      const byPath = new Map(this.touched.map((f) => [f.path, f]));
      for (const f of incoming) {
        const prev = byPath.get(f.path);
        byPath.set(f.path, {
          ...prev,
          ...f,
          exists: f.exists !== undefined ? f.exists : prev?.exists,
        });
      }
      this.touched = [...byPath.values()].sort(
        (a, b) => (b.last_seq || 0) - (a.last_seq || 0),
      );
    }
    if (touched?.latest_seq) {
      this._touchedSeq = Math.max(this._touchedSeq, touched.latest_seq);
    }
    this.commits = log?.commits || [];
    this.render();
  }

  async openDiff(path, { staged = false, scope = '' } = {}) {
    const gen = ++this._diffGen;
    this.diffPath = path;
    this.diffScope = scope === 'card' ? 'card' : '';
    this.diffData = null;
    this.render();
    this.root?.querySelector?.('.diff-box')?.scrollIntoView?.({ block: 'nearest' });
    let data = await this.api?.gitDiff(path, {
      staged,
      scope: this.diffScope,
    });
    if (
      !staged &&
      this.diffScope !== 'card' &&
      data &&
      !data.patch &&
      this._stagedOnly(path)
    ) {
      data = await this.api?.gitDiff(path, { staged: true });
    }
    if (gen !== this._diffGen) {
      return;
    }
    this.diffData = data;
    this.render();
  }

  _stagedOnly(path) {
    const hit = (this.status?.files || []).find((f) => f.path === path);
    return Boolean(hit?.staged && !hit?.unstaged);
  }

  _scopeKey() {
    return String(this.getScopeKey?.() || '');
  }

  _annButton(item) {
    const key = this._scopeKey();
    const id = annotationId(item);
    const existing = this.annotations.get(key, id);
    const hasDraft = Boolean(
      this.annotations.getDraft?.(key, id)?.trim(),
    );
    const btn = el(
      this.doc,
      'button',
      'diff-ann-btn' + (existing || hasDraft ? ' has-ann' : ''),
      existing ? '💬' : hasDraft ? '✎' : '+',
    );
    btn.type = 'button';
    btn.title = existing
      ? '编辑此行批注'
      : hasDraft
        ? '继续编辑未保存批注'
        : '添加此行批注';
    btn.setAttribute('aria-label', (existing ? '编辑批注 ' : '批注 ') + item.path + ' L' + String(item.line));
    btn.setAttribute('data-ann-toggle', id);
    btn.setAttribute('data-ann-path', item.path);
    btn.setAttribute('data-ann-line', String(item.line));
    btn.setAttribute('data-ann-side', item.side);
    btn.setAttribute('data-ann-code', String(item.code || '').slice(0, 300));
    return btn;
  }

  _annEditorRow(id) {
    const item = this._editingAnnDraft;
    if (!item || annotationId(item) !== id) {
      return null;
    }
    const key = this._scopeKey();
    const existing = this.annotations.get(key, id);
    const draftText = this.annotations.getDraft?.(key, id) || '';
    const wrap = el(this.doc, 'div', 'diff-ann-editor');
    const label = el(
      this.doc,
      'div',
      'diff-ann-editor-label muted',
      '批注 ' + item.path + (item.side === 'old' ? '（删除行 L' : ' #L') + String(item.line) + (item.side === 'old' ? '）' : ''),
    );
    const ta = el(this.doc, 'textarea', 'diff-ann-input');
    ta.rows = 2;
    ta.placeholder = '写下你的意见… (Enter 保存 · Shift+Enter 换行 · Esc 取消)';
    ta.value = draftText || (existing ? existing.comment : '');
    ta.setAttribute('data-ann-input', id);
    const acts = el(this.doc, 'div', 'diff-ann-editor-acts');
    acts.append(
      actionBtn(this.doc, '保存批注', 'data-ann-save', id),
      actionBtn(this.doc, '取消', 'data-ann-cancel'),
    );
    if (existing) {
      acts.appendChild(actionBtn(this.doc, '删除', 'data-ann-remove', id));
    }
    wrap.append(label, ta, acts);
    return wrap;
  }

  _renderAnnotationsBar(frag) {
    const pending = this.annotations.list(this._scopeKey());
    if (!pending.length) {
      return;
    }
    const files = new Set(pending.map((a) => a.path)).size;
    const bar = el(this.doc, 'div', 'chg-ann-bar');
    bar.appendChild(
      el(
        this.doc,
        'span',
        'chg-ann-summary',
        '待发送批注 (' + String(pending.length) + ') · 涉及 ' + String(files) + ' 个文件',
      ),
    );
    const send = actionBtn(this.doc, '汇总到草稿', 'data-ann-send-all');
    send.className = 'btn primary sm';
    send.title = '将全部批注整理到输入框草稿，确认后再发送';
    bar.append(send, actionBtn(this.doc, '清空', 'data-ann-clear-all'));
    frag.appendChild(bar);
  }

  _renderDiff(box) {
    if (!this.diffPath) {
      return;
    }
    const wrap = el(this.doc, 'div', 'diff-box');
    const head = el(this.doc, 'div', 'diff-head');
    const pathSpan = el(this.doc, 'span', 'diff-path', this.diffPath);
    head.append(pathSpan);
    if (this.diffScope === 'card') {
      head.appendChild(el(this.doc, 'span', 'chg-chip', '本卡净改动'));
    }
    head.append(
      actionBtn(this.doc, '打开文件', 'data-diff-open', this.diffPath),
      actionBtn(this.doc, '关闭', 'data-diff-close'),
    );
    wrap.appendChild(head);
    if (!this.diffData) {
      wrap.appendChild(el(this.doc, 'div', 'ws-empty', '正在加载 diff…'));
      box.appendChild(wrap);
      return;
    }
    if (this.diffData.error) {
      wrap.appendChild(
        el(this.doc, 'div', 'ws-empty', '无法读取该文件的 diff（受保护或二进制文件）。'),
      );
      box.appendChild(wrap);
      return;
    }
    if (this.diffData.binary) {
      wrap.appendChild(el(this.doc, 'div', 'ws-empty', '二进制文件改动，暂不支持文本预览。'));
      box.appendChild(wrap);
      return;
    }
    const hunks = parseUnifiedDiff(this.diffData.patch || '');
    if (!hunks.length) {
      wrap.appendChild(el(this.doc, 'div', 'ws-empty', '该文件暂无文本 diff。'));
      box.appendChild(wrap);
      return;
    }
    const body = el(this.doc, 'div', 'diff-body');
    let count = 0;
    if (this.mode === 'side') {
      for (const row of pairSideBySide(hunks)) {
        if (count++ >= MAX_DIFF_ROWS) {
          break;
        }
        if (row.type === 'hunk') {
          body.appendChild(el(this.doc, 'div', 'diff-hunk', row.header));
          continue;
        }
        const line = el(this.doc, 'div', 'diff-pair ' + row.type);
        const left = el(this.doc, 'div', 'diff-cell ' + (row.left ? row.type : 'empty'));
        left.append(
          el(this.doc, 'span', 'diff-ln', row.left ? String(row.left.ln) : ''),
          el(this.doc, 'code', 'diff-text', row.left ? row.left.text : ''),
        );
        const right = el(this.doc, 'div', 'diff-cell ' + (row.right ? row.type : 'empty'));
        right.append(
          el(this.doc, 'span', 'diff-ln', row.right ? String(row.right.ln) : ''),
          el(this.doc, 'code', 'diff-text', row.right ? row.right.text : ''),
        );
        let editor = null;
        if (row.left?.ln) {
          const li = { path: this.diffPath, line: row.left.ln, side: 'old', code: row.left.text };
          left.appendChild(this._annButton(li));
          if (annotationId(li) === this._editingAnnId) editor = this._annEditorRow(annotationId(li));
        }
        if (row.right?.ln) {
          const ri = { path: this.diffPath, line: row.right.ln, side: 'new', code: row.right.text };
          right.appendChild(this._annButton(ri));
          if (annotationId(ri) === this._editingAnnId) editor = this._annEditorRow(annotationId(ri));
        }
        line.append(left, right);
        if (editor) body.appendChild(editor);
        body.appendChild(line);
      }
    } else {
      for (const hunk of hunks) {
        body.appendChild(el(this.doc, 'div', 'diff-hunk', hunk.header));
        for (const row of hunk.rows) {
          if (count++ >= MAX_DIFF_ROWS) {
            break;
          }
          const sign = row.type === 'add' ? '+' : row.type === 'del' ? '-' : ' ';
          const line = el(this.doc, 'div', 'diff-row ' + row.type);
          line.append(
            el(this.doc, 'span', 'diff-ln', row.oldLn ? String(row.oldLn) : ''),
            el(this.doc, 'span', 'diff-ln', row.newLn ? String(row.newLn) : ''),
            el(this.doc, 'code', 'diff-text', sign + row.text),
          );
          let editor = null;
          if (row.type !== 'meta' && (row.newLn || row.oldLn)) {
            const side = row.type === 'del' || !row.newLn ? 'old' : 'new';
            const ln = side === 'old' ? row.oldLn : row.newLn;
            const item = { path: this.diffPath, line: ln, side, code: row.text };
            line.appendChild(this._annButton(item));
            const id = annotationId(item);
            if (id === this._editingAnnId) {
              editor = this._annEditorRow(id);
            }
          }
          body.appendChild(line);
          if (editor) body.appendChild(editor);
        }
      }
    }
    if (count >= MAX_DIFF_ROWS || this.diffData.truncated) {
      body.appendChild(
        el(this.doc, 'div', 'diff-trunc muted', 'diff 较长，已截断预览（可在文件中查看完整内容）。'),
      );
    }
    wrap.appendChild(body);
    box.appendChild(wrap);
  }

  _captureActiveDraft() {
    if (!this._editingAnnId || !this._editingAnnDraft) {
      return;
    }
    const ta = this.root?.querySelector?.('.diff-ann-input');
    if (
      ta &&
      ta.getAttribute?.('data-ann-input') === this._editingAnnId &&
      typeof ta.value === 'string'
    ) {
      this.annotations.setDraft?.(
        this._scopeKey(),
        this._editingAnnId,
        ta.value,
      );
    }
  }

  render() {
    if (!this.root) {
      return;
    }
    const prevScroll = this.root.scrollTop || 0;
    const active = this.doc.activeElement;
    let focusSel = '';
    if (active && this.root.contains?.(active) !== false) {
      for (const attr of ['data-chg-diff', 'data-chg-open-file', 'data-chg-refresh', 'data-chg-mode', 'data-chg-preview']) {
        const hit = active?.closest?.('[' + attr + ']');
        if (hit) {
          const val = hit.getAttribute(attr);
          focusSel = attr + '\0' + (val || '');
          break;
        }
      }
    }
    const oldSecs = Array.from(this.root.querySelectorAll?.('.chg-sec') || []).filter(
      (sec) => !sec.classList?.contains?.('chg-card-sec'),
    );
    const secKeys = ['touched', 'git', 'log'];
    oldSecs.forEach((sec, i) => {
      if (secKeys[i] && typeof sec.open === 'boolean') {
        this._secOpen[secKeys[i]] = sec.open;
      }
    });
    const st = this.status || {};
    const filesAll = st.files || [];
    this.onSummary?.({
      available: st.available !== false,
      isRepo: Boolean(st.is_repo),
      changeCount: filesAll.length,
      touchedCount: this.touched.length,
      truncated: Boolean(st.truncated),
    });
    const frag = this.doc.createDocumentFragment
      ? this.doc.createDocumentFragment()
      : el(this.doc, 'div');

    const head = el(this.doc, 'div', 'chg-head');
    const pill = el(this.doc, 'span', 'chg-branch', branchLabel(st) || '工作区');
    const modeBtn = actionBtn(
      this.doc, this.mode === 'side' ? '并排' : '统一', 'data-chg-mode',
    );
    const refreshBtn = actionBtn(this.doc, '刷新', 'data-chg-refresh');
    head.append(pill, modeBtn, refreshBtn);
    frag.appendChild(head);
    this._renderAnnotationsBar(frag);

    if (st.available === false) {
      const empty = el(
        this.doc, 'div', 'ws-empty',
        '当前会话未绑定工作区，可搜索文件夹绑定（/ws），或随分身读写自动定位项目。',
      );
      if (this.onBindWorkspace) {
        empty.appendChild(actionBtn(this.doc, '选择工作区', 'data-chg-bind-ws'));
      }
      frag.appendChild(empty);
      this.root.replaceChildren(frag);
      return;
    }
    if (st.degraded) {
      frag.appendChild(
        el(this.doc, 'div', 'ws-notice', '仓库 Git 元数据含自定义配置或指向外部目录，已停用只读 Git 预览。'),
      );
    } else if (!st.is_repo) {
      frag.appendChild(
        el(this.doc, 'div', 'ws-notice', '当前工作区不是 Git 仓库（仍可使用文件树与代码查看）。'),
      );
    }

    const touchedSec = el(this.doc, 'details', 'chg-sec');
    touchedSec.open = this._secOpen.touched;
    touchedSec.appendChild(
      el(this.doc, 'summary', 'chg-summary', '本会话触碰 (' + this.touched.length + ')'),
    );
    if (!this.touched.length) {
      touchedSec.appendChild(el(this.doc, 'div', 'ws-empty sm', '本会话暂未修改文件。'));
    }
    for (const item of this.touched.slice(0, 50)) {
      const row = el(this.doc, 'div', 'chg-row' + (item.exists ? '' : ' is-deleted'));
      const open = el(this.doc, 'button', 'chg-file', item.path);
      open.type = 'button';
      open.setAttribute('data-chg-open-file', item.path);
      row.appendChild(open);
      for (const spec of item.specialists || []) {
        row.appendChild(el(this.doc, 'span', 'chg-chip', spec));
      }
      if (!item.exists) {
        row.appendChild(el(this.doc, 'span', 'chg-chip is-deleted', '已删除'));
      }
      if (item.exists && isPreviewablePath(item.path) && this.onPreviewFile) {
        row.appendChild(actionBtn(this.doc, '预览', 'data-chg-preview', item.path));
      }
      touchedSec.appendChild(row);
    }
    frag.appendChild(touchedSec);

    const card = this.cardChanges;
    const cardFiles = card?.files || [];
    const cardCommits = card?.commits || [];
    if (card && (cardFiles.length || cardCommits.length)) {
      const cardSec = el(this.doc, 'details', 'chg-sec chg-card-sec');
      cardSec.open = true;
      const baseLabel = card.base_ref ? '（相对 ' + card.base_ref + '）' : '';
      cardSec.appendChild(
        el(
          this.doc,
          'summary',
          'chg-summary',
          '本卡净改动 (' + cardFiles.length + ')' + baseLabel,
        ),
      );
      if (cardCommits.length) {
        cardSec.appendChild(
          el(
            this.doc,
            'div',
            'ws-empty sm chg-card-commits',
            '本卡提交 ' + cardCommits.length + ' 个 · 最新：' + (cardCommits[0].subject || ''),
          ),
        );
      }
      for (const f of cardFiles.slice(0, 200)) {
        const row = el(this.doc, 'div', 'chg-row');
        row.appendChild(el(this.doc, 'span', 'chg-status s-' + f.status, f.status));
        const open = el(this.doc, 'button', 'chg-file', f.path);
        open.type = 'button';
        open.title = f.path;
        open.setAttribute('data-chg-card-diff', f.path);
        row.appendChild(open);
        const tags = [];
        if (f.untracked) tags.push('未跟踪');
        if (f.staged) tags.push('暂存');
        if (f.unstaged) tags.push('未暂存');
        if (f.committed) tags.push('已提交');
        for (const tag of tags) {
          row.appendChild(el(this.doc, 'span', 'chg-chip', tag));
        }
        cardSec.appendChild(row);
      }
      frag.appendChild(cardSec);
    }

    const files = st.files || [];
    const gitSec = el(this.doc, 'details', 'chg-sec');
    gitSec.open = this._secOpen.git;
    gitSec.appendChild(
      el(this.doc, 'summary', 'chg-summary', '未提交改动 (' + files.length + ')'),
    );
    this._renderDiff(gitSec);
    if (st.is_repo && !files.length) {
      gitSec.appendChild(el(this.doc, 'div', 'ws-empty sm', '工作区干净，没有未提交改动。'));
    }
    for (const f of files.slice(0, 200)) {
      const row = el(this.doc, 'div', 'chg-row');
      row.appendChild(el(this.doc, 'span', 'chg-status s-' + f.status, f.status));
      const open = el(this.doc, 'button', 'chg-file', f.path);
      open.type = 'button';
      open.title = f.path;
      open.setAttribute('data-chg-diff', f.path);
      const acts = el(this.doc, 'div', 'chg-actions');
      if (isPreviewablePath(f.path) && this.onPreviewFile) {
        acts.appendChild(actionBtn(this.doc, '预览', 'data-chg-preview', f.path));
      }
      acts.append(
        actionBtn(this.doc, '审查', 'data-chg-review', f.path),
        actionBtn(this.doc, '继续改', 'data-chg-edit', f.path),
        actionBtn(this.doc, '让分身还原', 'data-chg-rollback', f.path),
      );
      row.append(open, acts);
      gitSec.appendChild(row);
    }
    frag.appendChild(gitSec);

    if (st.is_repo) {
      const logSec = el(this.doc, 'details', 'chg-sec');
      logSec.open = this._secOpen.log;
      logSec.appendChild(
        el(this.doc, 'summary', 'chg-summary', '最近提交 (' + this.commits.length + ')'),
      );
      for (const c of this.commits) {
        const btn = el(this.doc, 'button', 'chg-commit');
        btn.type = 'button';
        btn.setAttribute('data-chg-commit', c.short_sha + '||' + c.subject);
        btn.append(
          el(this.doc, 'code', 'chg-sha', c.short_sha),
          el(this.doc, 'span', 'chg-subject', c.subject),
        );
        logSec.appendChild(btn);
      }
      frag.appendChild(logSec);
    }
    this.root.replaceChildren(frag);
    this.root.scrollTop = prevScroll;
    if (focusSel) {
      const [attr, val] = focusSel.split('\0');
      const cands = this.root.querySelectorAll?.('button') || [];
      const hit = Array.from(cands).find(
        (b) => b.getAttribute(attr) !== null && (b.getAttribute(attr) || '') === val,
      );
      hit?.focus?.({ preventScroll: true });
    }
    if (this._editingAnnId) {
      this.root.querySelector?.('.diff-ann-input')?.focus?.({ preventScroll: true });
    }
  }

  _saveEditingAnnotation() {
    const item = this._editingAnnDraft;
    if (!item) {
      return;
    }
    const key = this._scopeKey();
    const id = this._editingAnnId;
    const ta = this.root?.querySelector?.('.diff-ann-input');
    const comment = ta ? ta.value : '';
    this.annotations.set(key, {
      ...item,
      comment,
      scope: this.diffScope,
    });
    this.annotations.removeDraft?.(key, id);
    this._editingAnnId = '';
    this._editingAnnDraft = null;
    this.render();
  }

  _cancelEditingAnnotation() {
    if (this._editingAnnId) {
      this.annotations.removeDraft?.(this._scopeKey(), this._editingAnnId);
    }
    this._editingAnnId = '';
    this._editingAnnDraft = null;
    this.render();
  }

  _bind() {
    if (!this.root?.addEventListener) {
      return;
    }
    this.root.addEventListener('click', (ev) => {
      const t = ev.target;
      const hit = (attr) => t?.closest?.('[' + attr + ']');
      let btn;
      if ((btn = hit('data-ann-toggle'))) {
        const id = btn.getAttribute('data-ann-toggle');
        const same = this._editingAnnId === id;
        this._captureActiveDraft();
        if (same) {
          this._editingAnnId = '';
          this._editingAnnDraft = null;
        } else {
          this._editingAnnId = id;
          this._editingAnnDraft = {
            path: btn.getAttribute('data-ann-path') || this.diffPath,
            line: Number(btn.getAttribute('data-ann-line')) || 1,
            side: btn.getAttribute('data-ann-side') === 'old' ? 'old' : 'new',
            code: btn.getAttribute('data-ann-code') || '',
          };
        }
        this.render();
      } else if (hit('data-ann-save')) {
        this._saveEditingAnnotation();
      } else if (hit('data-ann-cancel')) {
        this._cancelEditingAnnotation();
      } else if ((btn = hit('data-ann-remove'))) {
        const key = this._scopeKey();
        const id = btn.getAttribute('data-ann-remove');
        this.annotations.remove(key, id);
        this.annotations.removeDraft?.(key, id);
        this._editingAnnId = '';
        this._editingAnnDraft = null;
        this.render();
      } else if (hit('data-ann-send-all')) {
        const key = this._scopeKey();
        const text = formatAnnotationsDraft(this.annotations.list(key), {
          worktreePath: String(this.api?.browseTarget || '').trim(),
        });
        if (text) {
          this.annotations.clear(key);
          this.annotations.clearDrafts?.(key);
          this._editingAnnId = '';
          this._editingAnnDraft = null;
          this.render();
          this.onSendAnnotations?.(text);
        }
      } else if (hit('data-ann-clear-all')) {
        this.annotations.clear(this._scopeKey());
        this.annotations.clearDrafts?.(this._scopeKey());
        this._editingAnnId = '';
        this._editingAnnDraft = null;
        this.render();
      } else if ((btn = hit('data-chg-bind-ws'))) {
        this.onBindWorkspace?.();
      } else if ((btn = hit('data-chg-refresh'))) {
        void this.refresh({ force: true });
      } else if ((btn = hit('data-chg-mode'))) {
        this.mode = this.mode === 'side' ? 'unified' : 'side';
        writeText(STORAGE_KEYS.diffMode, this.mode);
        this.render();
      } else if ((btn = hit('data-chg-card-diff'))) {
        void this.openDiff(btn.getAttribute('data-chg-card-diff'), { scope: 'card' });
      } else if ((btn = hit('data-chg-diff'))) {
        void this.openDiff(btn.getAttribute('data-chg-diff'));
      } else if ((btn = hit('data-diff-open')) || (btn = hit('data-chg-open-file'))) {
        const path =
          btn.getAttribute('data-diff-open') || btn.getAttribute('data-chg-open-file');
        this.onOpenFile?.(path);
      } else if ((btn = hit('data-diff-close'))) {
        this.diffPath = '';
        this.diffScope = '';
        this.diffData = null;
        this.render();
      } else if ((btn = hit('data-chg-review'))) {
        const p = btn.getAttribute('data-chg-review');
        this.onPromptAgent?.('请审查 `' + p + '` 的未提交改动，指出潜在 bug 与回归风险。');
      } else if ((btn = hit('data-chg-edit'))) {
        const p = btn.getAttribute('data-chg-edit');
        this.onPromptAgent?.('继续修改 `' + p + '`：');
      } else if ((btn = hit('data-chg-rollback'))) {
        this.onConfirmRollback?.(btn.getAttribute('data-chg-rollback'));
      } else if ((btn = hit('data-chg-preview'))) {
        this.onPreviewFile?.(btn.getAttribute('data-chg-preview'));
      } else if ((btn = hit('data-chg-commit'))) {
        const [sha, subject] = String(btn.getAttribute('data-chg-commit')).split('||');
        this.onPromptAgent?.('请帮我审查提交 ' + sha + '（' + (subject || '') + '）。');
      }
    });
    this.root.addEventListener('input', (ev) => {
      const ta = ev.target?.closest?.('.diff-ann-input');
      const id = ta?.getAttribute?.('data-ann-input');
      if (id && typeof ta.value === 'string') {
        this.annotations.setDraft?.(this._scopeKey(), id, ta.value);
      }
    });
    this.root.addEventListener('keydown', (ev) => {
      if (!ev.target?.closest?.('.diff-ann-input') || isImeComposing(ev)) {
        return;
      }
      if (ev.key === 'Enter' && !ev.shiftKey) {
        ev.preventDefault();
        this._saveEditingAnnotation();
      } else if (ev.key === 'Escape') {
        ev.preventDefault();
        ev.stopPropagation?.();
        this._cancelEditingAnnotation();
      }
    });
  }
}
