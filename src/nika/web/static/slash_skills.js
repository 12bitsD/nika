export const SKILL_NAME_RE = /^[a-z0-9][a-z0-9_-]{0,62}$/;

export const RESERVED_SLASH_NAMES = new Set([
  'new',
  'stop',
  'wish',
  'btw',
  'prove',
  'agent',
  'model',
  'ws',
  'rename',
  'set-home',
  'plan',
  'rewind',
  'archive',
  'help',
  'theme',
  'sessions',
  'dashboard',
  'files',
  'search',
]);

export class SlashSkillCatalog {
  constructor({
    api,
    getRole,
    onUpdated,
    ttlMs = 30000,
    now = () => Date.now(),
  }) {
    this.api = api;
    this.getRole = getRole || (() => 'main');
    this.onUpdated = onUpdated;
    this.ttlMs = ttlMs;
    this.now = now;
    this.cache = new Map();
    this.inflight = new Map();
    this.failed = new Set();
    this.seq = 0;
  }

  invalidate() {
    this.seq += 1;
    this.inflight.clear();
    for (const entry of this.cache.values()) {
      entry.ts = 0;
    }
  }

  list() {
    const role = this.getRole() || 'main';
    const hit = this.cache.get(role);
    if (hit && this.now() - hit.ts < this.ttlMs) {
      return hit.items;
    }
    void this.refresh(role);
    return hit ? hit.items : [];
  }

  has(name) {
    return this.list().some((s) => s.name === name);
  }

  async ready() {
    const role = this.getRole() || 'main';
    const hit = this.cache.get(role);
    if (hit && this.now() - hit.ts < this.ttlMs) {
      return;
    }
    await this.refresh(role);
    if (!this.cache.has(role)) {
      await this.refresh(role);
    }
  }

  async ensureSkill(name) {
    const role = this.getRole() || 'main';
    const now = this.now();
    const hit = this.cache.get(role);
    if (hit && hit.items.some((s) => s.name === name)) {
      return true;
    }
    const wasFresh = Boolean(hit && now - hit.ts < this.ttlMs);
    if (wasFresh && hit.missChecked) {
      return false;
    }
    if (hit) {
      hit.missChecked = true;
    }
    this.failed.delete(role);
    await this.refresh(role);
    const fresh = this.cache.get(role);
    if (!fresh) {
      return true;
    }
    const found = fresh.items.some((s) => s.name === name);
    if (wasFresh && !found) {
      fresh.missChecked = true;
    }
    return found;
  }

  isUnavailable() {
    const role = this.getRole() || 'main';
    return !this.cache.has(role) && this.failed.has(role);
  }

  refresh(role) {
    if (this.inflight.has(role)) {
      return this.inflight.get(role);
    }
    const seq = this.seq;
    const p = (async () => {
      try {
        const r = await this.api(
          '/api/skills/available?role=' + encodeURIComponent(role),
        );
        const data = r ? await r.json().catch(() => null) : null;
        if (seq !== this.seq) {
          return;
        }
        if (!r?.ok || !data?.ok || !Array.isArray(data.skills)) {
          this.failed.add(role);
          return;
        }
        const items = data.skills
          .filter((s) => s && typeof s.name === 'string')
          .map((s) => ({
            name: s.name,
            description:
              typeof s.description === 'string' ? s.description : '',
          }));
        this.failed.delete(role);
        this.cache.set(role, { items, ts: this.now() });
        this.onUpdated?.(role);
      } catch {
        this.failed.add(role);
      } finally {
        if (this.inflight.get(role) === p) {
          this.inflight.delete(role);
        }
      }
    })();
    this.inflight.set(role, p);
    return p;
  }
}

export function isSlashQuery(value) {
  if (typeof value !== 'string' || !value.startsWith('/')) {
    return false;
  }
  if (/\s/.test(value) || value.includes('/', 1)) {
    return false;
  }
  const rest = value.slice(1);
  if (/^\/[^/\s]+\.[A-Za-z0-9]+$/.test(value) || rest.includes('.')) {
    return false;
  }
  return true;
}

export function matchSlashEntries(value, commands, skills) {
  const query = String(value || '').slice(1).toLowerCase();
  const cmdPrefix = [];
  const cmdSub = [];
  for (const c of commands || []) {
    if (!c || typeof c.cmd !== 'string') {
      continue;
    }
    const cmdLower = c.cmd.toLowerCase();
    const desc = typeof c.desc === 'string' ? c.desc : '';
    const item = { ...c, desc, kind: 'command', section: '系统命令' };
    if (cmdLower.startsWith('/' + query)) {
      cmdPrefix.push(item);
    } else if (query && (cmdLower + ' ' + desc.toLowerCase()).includes(query)) {
      cmdSub.push(item);
    }
  }
  const validSkills = (skills || [])
    .filter((s) => {
      const name = typeof s?.name === 'string' ? s.name : '';
      return SKILL_NAME_RE.test(name) && !RESERVED_SLASH_NAMES.has(name);
    })
    .sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
  const skillPrefix = [];
  const skillSub = [];
  for (const s of validSkills) {
    const desc = typeof s.description === 'string' ? s.description : '';
    const item = {
      kind: 'skill',
      cmd: '/' + s.name,
      name: s.name,
      desc,
      section: 'Skills',
    };
    if (s.name.toLowerCase().startsWith(query)) {
      skillPrefix.push(item);
    } else if (query && (s.name + ' ' + desc).toLowerCase().includes(query)) {
      skillSub.push(item);
    }
  }
  const skillItems = [...skillPrefix, ...skillSub].slice(0, 30);
  return [...cmdPrefix, ...cmdSub, ...skillItems];
}
