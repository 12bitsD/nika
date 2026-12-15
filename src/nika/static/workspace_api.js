import { threadApiUrl } from './store.js';

const MAX_CACHE_ENTRIES = 60;

export function resolveBrowseTarget(target, browseTarget = '') {
  return target !== undefined
    ? String(target || '')
    : String(browseTarget || '');
}

export function withTargetQuery(params = {}, { target, browseTarget = '' } = {}) {
  const qs = new URLSearchParams(params);
  const effTarget = resolveBrowseTarget(target, browseTarget);
  if (effTarget) {
    qs.set('target', effTarget);
  } else {
    qs.delete('target');
  }
  return qs;
}

export class WorkspaceApiClient {
  constructor(fetchImpl) {
    this.fetch = fetchImpl || ((...args) => fetch(...args));
    this.threadKey = '';
    this.browseTarget = '';
    this._ctrl = null;
    this._gen = 0;
    this._cache = new Map();
    this._inflight = new Map();
  }

  setThread(tk) {
    const next = String(tk || '');
    if (next === this.threadKey) {
      return;
    }
    this.threadKey = next;
    this._gen += 1;
    this._ctrl?.abort();
    this._ctrl =
      typeof AbortController === 'function' ? new AbortController() : null;
    this._cache.clear();
    this._inflight.clear();
  }

  setBrowseTarget(path) {
    const next = String(path || '').trim();
    if (next === this.browseTarget) {
      return;
    }
    this.browseTarget = next;
    this._gen += 1;
    this._cache.clear();
    this._inflight.clear();
  }

  invalidate() {
    this._cache.clear();
  }

  async searchWorkspaces(q = '', { signal } = {}) {
    const qs = new URLSearchParams();
    if (q) {
      qs.set('q', String(q));
    }
    const url = '/api/workspaces/search' + (qs.toString() ? '?' + qs.toString() : '');
    try {
      const resp = await this.fetch(url, signal ? { signal } : {});
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        return { available: false, results: [], error: data.error || String(resp.status) };
      }
      return data;
    } catch (err) {
      if (err?.name === 'AbortError') {
        throw err;
      }
      return { available: false, results: [], error: String(err || 'network') };
    }
  }

  async setWorkspace(workspace, { threadKey } = {}) {
    const tk = String(threadKey ?? this.threadKey ?? '');
    if (!tk) {
      return { ok: false, status: 400, data: { error: 'no_thread' } };
    }
    const resp = await this.fetch(threadApiUrl(tk, '/workspace'), {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ workspace: String(workspace ?? '') }),
    });
    const data = await resp.json().catch(() => ({}));
    if (resp.ok) {
      this.invalidate();
    }
    return { ok: resp.ok, status: resp.status, data };
  }

  async _get(suffix, params = {}, { ttl = 0, refresh = false, target } = {}) {
    if (!this.threadKey) {
      return null;
    }
    if (!this._ctrl && typeof AbortController === 'function') {
      this._ctrl = new AbortController();
    }
    const qs = withTargetQuery(params, {
      target,
      browseTarget: this.browseTarget,
    });
    const url = threadApiUrl(this.threadKey, suffix) +
      (qs.toString() ? '?' + qs.toString() : '');
    const cacheKey = this.threadKey + ' ' + url;
    const now = Date.now();
    if (!refresh && ttl > 0 && this._cache.has(cacheKey)) {
      const hit = this._cache.get(cacheKey);
      if (now - hit.at < ttl) {
        this._cache.delete(cacheKey);
        this._cache.set(cacheKey, hit);
        return hit.data;
      }
    }
    if (!refresh && this._inflight.has(cacheKey)) {
      return this._inflight.get(cacheKey);
    }
    const gen = this._gen;
    const opt = this._ctrl ? { signal: this._ctrl.signal } : {};
    const req = (async () => {
      let resp;
      try {
        resp = await this.fetch(url, opt);
      } catch (err) {
        if (gen !== this._gen) {
          return null;
        }
        throw err;
      }
      if (gen !== this._gen) {
        return null;
      }
      const data = await resp.json().catch(() => ({}));
      if (gen !== this._gen) {
        return null;
      }
      if (!resp.ok) {
        return {
          available: false,
          error: data.error || String(resp.status),
          reason: data.reason || '',
          status: resp.status,
        };
      }
      if (ttl > 0) {
        this._cache.set(cacheKey, { at: Date.now(), data });
        while (this._cache.size > MAX_CACHE_ENTRIES) {
          this._cache.delete(this._cache.keys().next().value);
        }
      }
      return data;
    })();
    this._inflight.set(cacheKey, req);
    try {
      return await req;
    } finally {
      if (this._inflight.get(cacheKey) === req) {
        this._inflight.delete(cacheKey);
      }
    }
  }

  meta({ refresh = false } = {}) {
    return this._get('/workspace', {}, { ttl: 5000, refresh });
  }

  tree(path = '') {
    return this._get('/workspace/tree', { path });
  }

  fileIndex({ refresh = false } = {}) {
    return this._get(
      '/workspace/index',
      refresh ? { refresh: '1' } : {},
      { ttl: 30000, refresh },
    );
  }

  file(path, { offset = 1, limit = 500, refresh = false, target } = {}) {
    return this._get(
      '/workspace/file',
      { path, offset: String(offset), limit: String(limit) },
      { ttl: 30000, refresh, target },
    );
  }

  rawUrl(path, { target } = {}) {
    if (!this.threadKey) {
      return '';
    }
    const qs = withTargetQuery(
      { path: String(path || '') },
      { target, browseTarget: this.browseTarget },
    );
    return (
      threadApiUrl(this.threadKey, '/workspace/raw') + '?' + qs.toString()
    );
  }

  async fetchRaw(path, { as = 'text', ifNoneMatch = '', target } = {}) {
    if (!this.threadKey) {
      return null;
    }
    if (!this._ctrl && typeof AbortController === 'function') {
      this._ctrl = new AbortController();
    }
    const gen = this._gen;
    const opt = { cache: 'no-store' };
    if (this._ctrl) {
      opt.signal = this._ctrl.signal;
    }
    if (ifNoneMatch) {
      opt.headers = { 'If-None-Match': ifNoneMatch };
    }
    let resp;
    try {
      resp = await this.fetch(this.rawUrl(path, { target }), opt);
    } catch (err) {
      if (gen !== this._gen) {
        return null;
      }
      throw err;
    }
    if (gen !== this._gen) {
      return null;
    }
    if (resp.status === 304) {
      return { ok: true, status: 304, notModified: true, etag: ifNoneMatch };
    }
    if (!resp.ok) {
      const data = await resp.json().catch(() => ({}));
      return gen === this._gen
        ? {
            ok: false,
            status: resp.status,
            error: data.reason || data.error || String(resp.status),
          }
        : null;
    }
    const etag = resp.headers?.get?.('etag') || '';
    const body = as === 'blob' ? await resp.blob() : await resp.text();
    if (gen !== this._gen) {
      return null;
    }
    return { ok: true, status: resp.status, etag, [as]: body };
  }

  touched(afterSeq = 0, checkPaths = [], { target } = {}) {
    const params = { after_seq: String(afterSeq) };
    if (Array.isArray(checkPaths) && checkPaths.length) {
      params.check_paths = checkPaths.slice(0, 200).join(',');
    }
    return this._get('/workspace/touched', params, { target });
  }

  gitStatus({ refresh = false } = {}) {
    return this._get('/workspace/git/status', {}, { ttl: 5000, refresh });
  }

  gitCard({ refresh = false } = {}) {
    return this._get('/workspace/git/card', {}, { ttl: 5000, refresh });
  }

  gitDiff(path, { staged = false, scope = '' } = {}) {
    const params = { path, staged: staged ? '1' : '0' };
    if (scope === 'card') {
      params.scope = 'card';
    }
    return this._get('/workspace/git/diff', params);
  }

  gitLog({ limit = 15, path = '' } = {}) {
    return this._get(
      '/workspace/git/log',
      { limit: String(limit), path },
      { ttl: 10000 },
    );
  }
}
