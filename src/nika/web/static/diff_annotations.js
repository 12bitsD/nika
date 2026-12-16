const MAX_BUCKETS = 32;
const MAX_PER_BUCKET = 200;

export function annotationId({ path, side, line }) {
  return String(path || '') + '\0' + (side === 'old' ? 'old' : 'new') + '\0' + String(Number(line) || 0);
}

export function worktreeScopeNote(worktreePath) {
  const target = String(worktreePath || '').trim();
  if (!target || target.length > 300) {
    return '';
  }
  return '（以下位置基于本卡副本 ' + target + '，主仓尚未合入这些改动）';
}

export function formatAnnotationsDraft(items, { worktreePath = '' } = {}) {
  const list = (items || [])
    .filter((it) => it && String(it.comment || '').trim())
    .sort(
      (a, b) =>
        String(a.path).localeCompare(String(b.path)) ||
        Number(a.line) - Number(b.line) ||
        String(a.side).localeCompare(String(b.side)),
    );
  if (!list.length) {
    return '';
  }
  const out = [
    '请处理以下代码批注（共 ' +
      String(list.length) +
      ' 条）' +
      worktreeScopeNote(worktreePath) +
      '：',
    '',
  ];
  list.forEach((it, idx) => {
    const ln = Math.max(1, Number(it.line) || 1);
    const ref =
      it.side === 'old'
        ? '`' + it.path + '`（删除行 L' + String(ln) + '）'
        : '`' + it.path + '#L' + String(ln) + '`';
    const code = String(it.code || '').trimEnd().slice(0, 300);
    const comment = String(it.comment || '').trim();
    out.push(String(idx + 1) + '. ' + ref);
    if (code) {
      out.push('   > ' + code);
    }
    out.push('   批注：' + comment);
  });
  return out.join('\n') + '\n';
}

export class DiffAnnotationStore {
  constructor() {
    this.buckets = new Map();
    this.drafts = new Map();
  }

  _draftKey(scopeKey, id) {
    return String(scopeKey || '') + '\0' + String(id || '');
  }

  getDraft(scopeKey, id) {
    return this.drafts.get(this._draftKey(scopeKey, id)) || '';
  }

  setDraft(scopeKey, id, text) {
    const k = this._draftKey(scopeKey, id);
    const val = String(text ?? '');
    if (!val) {
      this.drafts.delete(k);
      return;
    }
    this.drafts.delete(k);
    this.drafts.set(k, val);
    while (this.drafts.size > 256) {
      this.drafts.delete(this.drafts.keys().next().value);
    }
  }

  removeDraft(scopeKey, id) {
    this.drafts.delete(this._draftKey(scopeKey, id));
  }

  clearDrafts(scopeKey) {
    const prefix = String(scopeKey || '') + '\0';
    for (const k of this.drafts.keys()) {
      if (k.startsWith(prefix)) {
        this.drafts.delete(k);
      }
    }
  }

  _bucket(key, create = false) {
    const k = String(key || '');
    if (this.buckets.has(k)) {
      const val = this.buckets.get(k);
      this.buckets.delete(k);
      this.buckets.set(k, val);
      return val;
    }
    if (!create) {
      return null;
    }
    const map = new Map();
    this.buckets.set(k, map);
    while (this.buckets.size > MAX_BUCKETS) {
      this.buckets.delete(this.buckets.keys().next().value);
    }
    return map;
  }

  list(key) {
    const bucket = this._bucket(key, false);
    return bucket ? Array.from(bucket.values()) : [];
  }

  get(key, id) {
    const bucket = this._bucket(key, false);
    return bucket ? bucket.get(id) || null : null;
  }

  set(key, item) {
    const comment = String(item?.comment || '').trim();
    const id = annotationId(item || {});
    const bucket = this._bucket(key, Boolean(comment));
    if (!bucket) {
      return;
    }
    if (!comment) {
      bucket.delete(id);
      return;
    }
    bucket.delete(id);
    bucket.set(id, {
      path: String(item.path || ''),
      line: Math.max(1, Number(item.line) || 1),
      side: item.side === 'old' ? 'old' : 'new',
      code: String(item.code || ''),
      comment,
      scope: item.scope === 'card' ? 'card' : '',
    });
    while (bucket.size > MAX_PER_BUCKET) {
      bucket.delete(bucket.keys().next().value);
    }
  }

  remove(key, id) {
    const bucket = this._bucket(key, false);
    bucket?.delete(id);
  }

  clear(key) {
    this.buckets.delete(String(key || ''));
  }

  clearAll() {
    this.buckets.clear();
    this.drafts.clear();
  }
}
