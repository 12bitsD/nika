const DENIED_SEGMENTS = new Set([
  '.git', '.ssh', '.nika', 'node_modules', '__pycache__', '.hg', '.svn',
  '.aws', '.kube', '.gnupg', '.netrc', '.npmrc', '.envrc', '.s3cfg',
  '.dockercfg', '.worktrees', 'venv', '.venv',
]);

function isSensitiveSegment(seg) {
  const s = String(seg || '').toLowerCase();
  return (
    DENIED_SEGMENTS.has(s) ||
    s === '.env' ||
    s.startsWith('.env.') ||
    s.startsWith('id_') ||
    s.startsWith('credentials') ||
    s.startsWith('nika.db') ||
    s === 'secrets' ||
    s.startsWith('secrets.') ||
    /\.(pem|key|tfvars|p12|pfx|kdbx)$/i.test(s)
  );
}

export function isSafeWorkspacePath(raw, { allowEmpty = false } = {}) {
  const text = String(raw || '').trim();
  if (!text) {
    return Boolean(allowEmpty);
  }
  if (
    text.length > 512 ||
    text.startsWith('/') ||
    text.startsWith('~') ||
    /[\s`<>:"'\\?*]/.test(text) ||
    text.includes('…') ||
    text.includes('...') ||
    /^[a-z][a-z0-9+.-]*:/i.test(text)
  ) {
    return false;
  }
  const segs = text.split('/');
  if (segs.length > 32) {
    return false;
  }
  for (const seg of segs) {
    if (!seg || seg === '.' || seg === '..' || isSensitiveSegment(seg)) {
      return false;
    }
  }
  return true;
}

function parseSummaryToken(raw) {
  let s = String(raw || '').trim();
  if (s.startsWith('`') && s.endsWith('`') && s.length >= 2) {
    s = s.slice(1, -1);
  }
  let line = 1;
  let endLine = 0;
  const hash = s.match(/^(.*?)#L(\d+)(?:-L?(\d+))?$/i);
  const colon = !hash ? s.match(/^(.*?):(\d+)(?:-(\d+))?$/) : null;
  const m = hash || colon;
  if (m) {
    s = m[1];
    line = Number(m[2]) || 1;
    endLine = Number(m[3]) || 0;
  }
  while (s.startsWith('./')) {
    s = s.slice(2);
  }
  return { path: s, line, endLine };
}

export function extractToolFileRefs(tool) {
  if (!tool || tool.is_error) {
    return [];
  }
  const name = String(tool.name || '');
  const refs = [];
  const ws = tool.ws;
  if (ws && typeof ws === 'object') {
    const op =
      ws.op === 'write' ? 'write' : ws.op === 'bash' ? 'bash' : 'read';
    if (ws.path && isSafeWorkspacePath(ws.path)) {
      refs.push({ path: String(ws.path), op, line: 1, endLine: 0, tool: name });
    }
    if (ws.cwd && isSafeWorkspacePath(ws.cwd, { allowEmpty: true })) {
      refs.push({
        path: '',
        cwd: String(ws.cwd),
        op: 'bash',
        line: 1,
        endLine: 0,
        tool: name,
      });
    }
    if (refs.length) {
      return refs;
    }
  }
  if (tool.edit && tool.edit.path && isSafeWorkspacePath(tool.edit.path)) {
    refs.push({
      path: String(tool.edit.path),
      op: 'write',
      line: 1,
      endLine: 0,
      tool: name || 'edit',
    });
    return refs;
  }
  if (
    ['read', 'write', 'edit', 'batch_edit', 'grep', 'glob'].includes(name) &&
    tool.args_summary
  ) {
    const parsed = parseSummaryToken(tool.args_summary);
    if (isSafeWorkspacePath(parsed.path)) {
      const writeTools = ['write', 'edit', 'batch_edit'];
      refs.push({
        path: parsed.path,
        op: writeTools.includes(name) ? 'write' : 'read',
        line: parsed.line,
        endLine: parsed.endLine,
        tool: name,
      });
    }
  }
  return refs;
}

export class SessionActivityTracker {
  constructor({ maxThreads = 8, maxFiles = 100 } = {}) {
    this.maxThreads = maxThreads;
    this.maxFiles = maxFiles;
    this.threadKey = '';
    this._threads = new Map();
    this._clock = 0;
  }

  _ensure(tk) {
    let st = this._threads.get(tk);
    if (!st) {
      st = {
        files: new Map(),
        activeDir: '',
        unreadWrites: 0,
        unreadReads: 0,
        seq: 0,
      };
      this._threads.set(tk, st);
    }
    this._threads.delete(tk);
    this._threads.set(tk, st);
    while (this._threads.size > this.maxThreads) {
      const oldest = this._threads.keys().next().value;
      this._threads.delete(oldest);
    }
    return st;
  }

  _state() {
    return this._ensure(this.threadKey || '');
  }

  setThread(tk) {
    this.threadKey = String(tk || '');
    this._ensure(this.threadKey);
  }

  clear() {
    this._threads.clear();
    this.threadKey = '';
  }

  _touchFile(st, path, op, { specialist = 'main', tool = '', line = 1, endLine = 0, exists = true } = {}) {
    let rec = st.files.get(path);
    if (!rec) {
      const idx = path.lastIndexOf('/');
      rec = {
        path,
        name: idx >= 0 ? path.slice(idx + 1) : path,
        dir: idx >= 0 ? path.slice(0, idx) : '',
        op: 'read',
        reads: 0,
        writes: 0,
        specialists: new Set(),
        lastTool: '',
        lastAt: 0,
        line: 1,
        endLine: 0,
        exists: true,
      };
      st.files.set(path, rec);
    }
    if (op === 'write') {
      rec.writes += 1;
      rec.op = 'write';
      st.unreadWrites += 1;
    } else if (op === 'read') {
      rec.reads += 1;
      st.unreadReads += 1;
    }
    if (specialist) {
      rec.specialists.add(specialist);
    }
    rec.lastTool = tool || rec.lastTool;
    rec.lastAt = ++this._clock;
    rec.line = line || rec.line || 1;
    rec.endLine = endLine || 0;
    rec.exists = exists;
    if (rec.dir) {
      st.activeDir = rec.dir;
    }
    while (st.files.size > this.maxFiles) {
      let oldestKey = '';
      let oldestAt = Infinity;
      for (const [k, v] of st.files) {
        if (v.lastAt < oldestAt) {
          oldestAt = v.lastAt;
          oldestKey = k;
        }
      }
      if (!oldestKey) {
        break;
      }
      st.files.delete(oldestKey);
    }
    return rec;
  }

  recordStep(payload, { specialist = 'main' } = {}) {
    const st = this._state();
    const refs = [];
    let wrote = false;
    for (const tool of payload?.tools || []) {
      for (const ref of extractToolFileRefs(tool)) {
        refs.push(ref);
        if (ref.op === 'write') {
          wrote = true;
        }
        if (ref.op === 'bash') {
          if (ref.cwd) {
            st.activeDir = ref.cwd;
          }
          continue;
        }
        this._touchFile(st, ref.path, ref.op, {
          specialist,
          tool: ref.tool,
          line: ref.line,
          endLine: ref.endLine,
        });
      }
    }
    return { wrote, refs };
  }

  mergeTouched(data) {
    if (!data || data.available === false) {
      return;
    }
    const st = this._state();
    if (data.latest_seq) {
      st.seq = Math.max(st.seq, Number(data.latest_seq) || 0);
    }
    for (const f of data.files || []) {
      if (!isSafeWorkspacePath(f.path)) {
        continue;
      }
      const specs = Array.isArray(f.specialists) && f.specialists.length
        ? f.specialists
        : ['main'];
      const isWrite =
        f.op === 'write' ||
        Boolean(f.ops && (f.ops.write || f.ops.edit)) ||
        ['write', 'edit', 'batch_edit'].includes(f.last_tool);
      const rec = this._touchFile(
        st,
        f.path,
        isWrite ? 'write' : 'read',
        { specialist: specs[0], tool: f.last_tool || '' },
      );
      rec.exists = f.exists !== false;
      rec.lastAt = Number(f.last_seq) || rec.lastAt;
      for (const sp of specs) {
        rec.specialists.add(sp);
      }
      if (isWrite) {
        rec.writes = Math.max(
          rec.writes,
          Number(f.ops?.write || 0) + Number(f.ops?.edit || 0) || 1,
        );
      }
      st.unreadWrites = 0;
      st.unreadReads = 0;
    }
    if (typeof data.active_dir === 'string' && data.active_dir) {
      st.activeDir = data.active_dir;
    }
  }

  markSeen() {
    const st = this._state();
    st.unreadWrites = 0;
    st.unreadReads = 0;
  }

  recentFiles(limit = 8) {
    const st = this._state();
    return [...st.files.values()]
      .sort((a, b) => {
        if (b.lastAt !== a.lastAt) {
          return b.lastAt - a.lastAt;
        }
        return (b.writes > 0 ? 1 : 0) - (a.writes > 0 ? 1 : 0);
      })
      .slice(0, limit)
      .map((r) => ({ ...r, specialists: [...r.specialists] }));
  }

  knownPaths(limit = 100) {
    return this.recentFiles(limit).map((r) => r.path);
  }

  activeDirectory() {
    return this._state().activeDir || '';
  }

  heatFor(path) {
    const rec = this._state().files.get(String(path || ''));
    return rec ? rec.op : '';
  }

  unread() {
    const st = this._state();
    return { writes: st.unreadWrites, reads: st.unreadReads };
  }
}
