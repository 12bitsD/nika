const DEFAULT_CONTEXT_WINDOW = 970000;

const DEFAULT_IDS = {
  overlay: 'modelCfgOverlay',
  list: 'modelCfgList',
  alias: 'modelCfgAlias',
  modelId: 'modelCfgId',
  provider: 'modelCfgProvider',
  vision: 'modelCfgVision',
  fallback: 'modelCfgFallback',
  contextWindow: 'modelCfgContextWindow',
  inputCost: 'modelCfgInputCost',
  outputCost: 'modelCfgOutputCost',
  cachedCost: 'modelCfgCachedCost',
  suggest: 'modelCfgSuggest',
  remoteSection: 'modelCfgRemoteSection',
  remoteList: 'modelCfgRemoteList',
  status: 'modelCfgStatus',
  closeBtn: 'modelCfgCloseBtn',
  saveBtn: 'modelCfgSaveBtn',
  remoteBtn: 'modelCfgRemoteBtn',
  dreamingCard: 'dreamingModelCard',
  dreamingSelect: 'dreamingModelSelect',
  dreamingSaveBtn: 'dreamingModelSaveBtn',
  dreamingCurrent: 'dreamingModelCurrent',
};

function formatContextWindow(value) {
  const n = Number(value) || DEFAULT_CONTEXT_WINDOW;
  if (n >= 1000 && n % 1000 === 0) {
    return String(n / 1000) + 'K';
  }
  return String(n);
}

function parseContextWindow(raw) {
  const text = String(raw ?? '').trim();
  if (!text) {
    return DEFAULT_CONTEXT_WINDOW;
  }
  const n = Number(text);
  if (!Number.isInteger(n) || n < 1024) {
    return null;
  }
  return n;
}

function formatPrice(rate) {
  if (rate === null || rate === undefined || rate === '') {
    return '';
  }
  const n = Number(rate);
  if (!Number.isFinite(n)) {
    return '';
  }
  return '$' + n.toFixed(n > 0 && n < 0.01 ? 4 : 2).replace(/\.?0+$/, '');
}

function readPricingField(raw, label) {
  const text = String(raw ?? '').trim();
  if (!text) {
    return { skip: true };
  }
  const value = Number(text);
  if (!Number.isFinite(value) || value < 0) {
    return { error: `${label}须为非负数字（留空不修改，填 0 清零）` };
  }
  return { value };
}

export function suggestAlias(modelId, existing = []) {
  const taken = new Set(existing);
  const stripped = String(modelId || '')
    .trim()
    .replace(/^kimi-/i, '')
    .replace(/[^A-Za-z0-9_.-]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 32);
  const base = stripped || 'model';
  if (!taken.has(base)) {
    return base;
  }
  for (let i = 2; i < 100; i += 1) {
    const candidate = base + '-' + String(i);
    if (!taken.has(candidate)) {
      return candidate;
    }
  }
  return base + '-' + String(Date.now() % 1000);
}

export function switchSettingsTab(doc, tab) {
  const panels = {
    model: 'modelCfgBody',
    skills: 'skillsCfgPanel',
  };
  const tabs = {
    model: 'settingsTabModel',
    skills: 'settingsTabSkills',
  };
  const active = panels[tab] ? tab : 'model';
  for (const [key, panelId] of Object.entries(panels)) {
    doc.getElementById(panelId)?.classList.toggle('hidden', key !== active);
    const btn = doc.getElementById(tabs[key]);
    btn?.classList.toggle('active', key === active);
    btn?.setAttribute('aria-selected', key === active ? 'true' : 'false');
  }
}

export class ModelSettingsController {
  constructor(doc, els = {}, hooks = {}) {
    this.doc = doc;
    this.hooks = hooks;
    this.els = {};
    Object.entries(DEFAULT_IDS).forEach(([key, id]) => {
      this.els[key] = els[key] || doc.getElementById(id);
    });
    this.data = { default: '', models: [], providers: [] };
    this.remoteModels = [];
    this.suggestIndex = 0;
    this._aliasTouched = false;
    this.bind();
  }

  isOpen() {
    return !this.els.overlay.classList.contains('hidden');
  }

  isSuggestOpen() {
    return !this.els.suggest.classList.contains('hidden');
  }

  bind() {
    this.els.closeBtn.onclick = () => this.close();
    this.els.saveBtn.onclick = () => {
      void this.save();
    };
    this.els.remoteBtn.onclick = () => {
      void this.loadRemote();
    };
    if (this.els.dreamingSaveBtn) {
      this.els.dreamingSaveBtn.onclick = () => {
        void this.saveDreamingModel();
      };
    }
    this.els.alias.addEventListener('input', () => {
      this._aliasTouched = true;
    });
    this.els.modelId.addEventListener('input', () => this.onModelIdInput());
    this.els.modelId.addEventListener('focus', () => {
      if (this.remoteModels.length) {
        this.openSuggest();
      }
    });
    this.els.modelId.addEventListener('keydown', (e) => this.handleIdKey(e));
    this.els.overlay.addEventListener('mousedown', (e) => {
      this.handleOverlayMouseDown(e);
    });
    this.els.overlay.addEventListener('keydown', (e) => {
      this.handleOverlayKeyDown(e);
    });
  }

  handleOverlayMouseDown(e) {
    const insideSuggest =
      e.target === this.els.modelId || this.els.suggest.contains?.(e.target);
    if (!insideSuggest) {
      this.closeSuggest();
    }
    if (e.target === this.els.overlay) {
      this.close();
    }
  }

  handleOverlayKeyDown(e) {
    if (e.key !== 'Escape') {
      return;
    }
    e.preventDefault();
    e.stopPropagation?.();
    if (this.isSuggestOpen()) {
      this.closeSuggest();
    } else {
      this.close();
    }
  }

  setStatus(msg, isError = false) {
    this.els.status.textContent = msg;
    this.els.status.classList.toggle('err-text', isError);
  }

  existingAliases() {
    return (this.data.models || []).map((m) => m.alias);
  }

  syncAlias() {
    if (!this._aliasTouched) {
      this.els.alias.value = suggestAlias(
        this.els.modelId.value,
        this.existingAliases(),
      );
    }
  }

  onModelIdInput() {
    this.syncAlias();
    if (this.remoteModels.length) {
      this.openSuggest();
    } else {
      this.closeSuggest();
    }
  }

  suggestValues() {
    const raw = this.els.modelId.value.trim();
    const q = raw.toLowerCase();
    if (!q) {
      return this.remoteModels;
    }
    const hits = this.remoteModels.filter((id) =>
      id.toLowerCase().includes(q),
    );
    return hits.length ? hits : [raw];
  }

  openSuggest() {
    if (!this.remoteModels.length) {
      return;
    }
    this.suggestIndex = 0;
    this.els.suggest.classList.remove('hidden');
    this.els.modelId.setAttribute('aria-expanded', 'true');
    this.renderSuggest();
  }

  closeSuggest() {
    this.els.suggest.classList.add('hidden');
    this.els.modelId.setAttribute('aria-expanded', 'false');
  }

  renderSuggest() {
    const box = this.els.suggest;
    box.textContent = '';
    const raw = this.els.modelId.value.trim();
    const values = this.suggestValues();
    values.forEach((id, i) => {
      const isCustom = !this.remoteModels.includes(id);
      const row = this.doc.createElement('div');
      row.className =
        'model-cfg-suggest-item' +
        (isCustom ? ' custom' : '') +
        (i === this.suggestIndex ? ' active' : '');
      row.dataset.value = id;
      row.setAttribute('role', 'option');
      row.textContent = isCustom ? '使用自定义模型 ID: ' + id : id;
      row.onmousedown = (e) => {
        e.preventDefault();
        this.pickRemote(id);
      };
      box.appendChild(row);
    });
  }

  pickRemote(id) {
    if (!id) {
      return;
    }
    this.els.modelId.value = id;
    this.syncAlias();
    this.closeSuggest();
    this.els.alias.focus();
  }

  moveSuggest(delta) {
    const count = this.els.suggest.children.length;
    if (!count) {
      return;
    }
    this.suggestIndex = (this.suggestIndex + delta + count) % count;
    this.renderSuggest();
    this.els.suggest.children[this.suggestIndex]?.scrollIntoView?.({
      block: 'nearest',
    });
  }

  handleIdKey(e) {
    if (!this.isSuggestOpen()) {
      if (e.key === 'ArrowDown' && this.remoteModels.length) {
        e.preventDefault();
        this.openSuggest();
      }
      return;
    }
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      this.moveSuggest(e.key === 'ArrowDown' ? 1 : -1);
    } else if (e.key === 'Enter') {
      e.preventDefault();
      const active = this.els.suggest.children[this.suggestIndex];
      this.pickRemote(active?.dataset.value || this.els.modelId.value.trim());
    } else if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation?.();
      this.closeSuggest();
    }
  }

  fillSelect(sel, values, current, emptyLabel = '') {
    sel.textContent = '';
    if (emptyLabel) {
      const opt = this.doc.createElement('option');
      opt.value = '';
      opt.textContent = emptyLabel;
      sel.appendChild(opt);
    }
    values.forEach((v) => {
      const opt = this.doc.createElement('option');
      opt.value = v;
      opt.textContent = v;
      sel.appendChild(opt);
    });
    sel.value = current;
  }

  async open(tab = 'model') {
    this._aliasTouched = false;
    if (this.els.contextWindow && !this.els.contextWindow.value) {
      this.els.contextWindow.value = String(DEFAULT_CONTEXT_WINDOW);
    }
    this.hooks.onTabChange?.(tab);
    this.els.overlay.classList.remove('hidden');
    this.setStatus('正在加载模型配置…');
    await this.refresh();
    if (this.els.overlay.classList.contains('hidden')) return;
    this.els.modelId.focus();
  }

  close() {
    this.closeSuggest();
    this.els.overlay.classList.add('hidden');
    this.hooks.onClose?.();
    this.hooks.focusComposer?.();
  }

  async refresh() {
    const role = this.hooks.getSpecialist?.() || 'main';
    const r = await this.hooks.api(
      '/api/models?specialist=' + encodeURIComponent(role),
    );
    const data = await r.json().catch(() => ({}));
    if (!r.ok || !data.ok) {
      this.setStatus('加载失败: ' + (data.error || String(r.status)), true);
      return;
    }
    this.data = data;
    const providers = (data.providers || []).map((p) => p.name);
    const provCur = this.els.provider.value || providers[0] || '';
    this.fillSelect(this.els.provider, providers, provCur);
    const aliases = this.existingAliases().filter(
      (a) => a !== this.els.alias.value,
    );
    this.fillSelect(
      this.els.fallback,
      aliases,
      this.els.fallback.value,
      '无降级',
    );
    this.renderList();
    this.renderRemoteList();
    const baseHint = '保存后立即生效，无需重启；通过 /model 随时切换。';
    this.setStatus(
      this.remoteModels.length
        ? '已拉取 ' + String(this.remoteModels.length) + ' 个网关模型 · ' + baseHint
        : baseHint,
    );
    await this.refreshDreamingModel();
  }

  async refreshDreamingModel() {
    const sel = this.els.dreamingSelect;
    if (!sel) {
      return;
    }
    let info = null;
    try {
      const r = await this.hooks.api('/api/models/dreaming');
      const data = await r.json().catch(() => ({}));
      if (r.ok && data.ok && typeof data.alias === 'string') {
        info = data;
      }
    } catch {
      info = null;
    }
    const defaultAlias = String(info?.default || this.data.default || 'default');
    const configured = String(info?.configured_alias || 'default');
    const effective = String(
      info?.alias || this.data.current?.model || defaultAlias,
    );
    const modelId = String(info?.model_id || '');
    const catalogModels = Array.isArray(this.data.models) ? this.data.models : [];
    const available = Array.isArray(info?.available) && info.available.length
      ? info.available
      : catalogModels.filter((m) => m && m.configured !== false);
    const options = [
      { value: 'default', label: `跟随默认模型 (${defaultAlias})` },
    ];
    available.forEach((item) => {
      if (!item || !item.alias || item.alias === 'default') {
        return;
      }
      const mid = item.model_id ? ` · ${item.model_id}` : '';
      options.push({ value: item.alias, label: `${item.alias}${mid}` });
    });
    if (
      configured !== 'default' &&
      !options.some((o) => o.value === configured)
    ) {
      options.push({ value: configured, label: configured });
    }
    sel.textContent = '';
    options.forEach((opt) => {
      const el = this.doc.createElement('option');
      el.value = opt.value;
      el.textContent = opt.label;
      sel.appendChild(el);
    });
    sel.value = configured;
    if (this.els.dreamingCurrent) {
      const suffix = modelId && modelId !== effective ? ` (${modelId})` : '';
      const usable = info && 'usable' in info
        ? (info.usable ? '可用' : '不可用')
        : '就绪';
      this.els.dreamingCurrent.textContent =
        `当前生效：${effective}${suffix} · ${usable} · 保存后热生效`;
    }
  }

  async saveDreamingModel() {
    const alias = String(this.els.dreamingSelect?.value || 'default');
    try {
      const r = await this.hooks.api('/api/models/dreaming', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ alias }),
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok || !data.ok) {
        this.setStatus(
          '保存记忆模型失败: ' + (data.error || String(r.status)),
          true,
        );
        return;
      }
      this.hooks.notify?.('已保存记忆整理模型');
      await this.refreshDreamingModel();
    } catch (err) {
      this.setStatus('保存记忆模型失败: ' + err.message, true);
    }
  }

  renderRemoteList() {
    const section = this.els.remoteSection;
    const list = this.els.remoteList;
    list.textContent = '';
    if (!this.remoteModels.length) {
      section.classList.add('hidden');
      return;
    }
    section.classList.remove('hidden');
    const configured = new Map(
      (this.data.models || []).map((m) => [m.model_id, m.alias]),
    );
    this.remoteModels.forEach((id) => {
      list.appendChild(this.buildRemoteRow(id, configured.get(id) || ''));
    });
  }

  buildRemoteRow(id, configuredAlias) {
    const row = this.doc.createElement('div');
    const isConfigured = Boolean(configuredAlias);
    row.className =
      'model-cfg-row model-cfg-remote-row' +
      (isConfigured ? ' configured' : '');
    const meta = this.doc.createElement('div');
    meta.className = 'model-cfg-meta';
    meta.textContent = isConfigured ? id + '  →  ' + configuredAlias : id;
    row.appendChild(meta);
    if (isConfigured) {
      const badge = this.doc.createElement('span');
      badge.className = 'model-cfg-badge';
      badge.textContent = '✓ 已配置';
      row.appendChild(badge);
      return row;
    }
    const addBtn = this.actionBtn('＋ 添加', (e) => {
      e?.stopPropagation?.();
      this._aliasTouched = false;
      this.pickRemote(id);
    });
    row.appendChild(addBtn);
    row.onclick = () => {
      this._aliasTouched = false;
      this.pickRemote(id);
    };
    return row;
  }

  renderList() {
    const list = this.els.list;
    list.textContent = '';
    (this.data.models || []).forEach((m) => {
      list.appendChild(this.buildRow(m));
    });
  }

  buildRow(m) {
    const row = this.doc.createElement('div');
    row.className = 'model-cfg-row';
    const meta = this.doc.createElement('div');
    meta.className = 'model-cfg-meta';
    const isDef = m.alias === this.data.default;
    const inRate = formatPrice(m.input_cost_per_1m);
    const outRate = formatPrice(m.output_cost_per_1m);
    const cachedRate =
      m.cached_input_cost_per_1m !== undefined &&
      m.cached_input_cost_per_1m !== null &&
      Number(m.cached_input_cost_per_1m) > 0
        ? '缓存 ' + formatPrice(m.cached_input_cost_per_1m) + '/1M'
        : '';
    const priced = m.priced !== false && (inRate || outRate);
    const priceText = priced
      ? `单价 入${inRate || '$0'} / 出${outRate || '$0'}/1M` +
        (cachedRate ? ' · ' + cachedRate : '')
      : '未定价（点击编辑补充单价）';
    const tags = [
      m.alias + ' · ' + m.model_id,
      isDef ? '默认' : '',
      m.vision ? '视觉' : '',
      '上下文 ' + formatContextWindow(m.context_window),
      priceText,
      m.fallback ? '降级→' + m.fallback : '',
    ]
      .filter(Boolean)
      .join('  |  ');
    meta.textContent = tags;
    const actions = this.doc.createElement('div');
    actions.className = 'model-cfg-actions';
    actions.append(
      this.actionBtn('编辑', () => this.edit(m)),
      this.actionBtn(isDef ? '当前默认' : '设为默认', () => {
        void this.setDefault(m.alias);
      }),
      this.actionBtn('删除', () => {
        void this.remove(m.alias);
      }),
    );
    row.append(meta, actions);
    return row;
  }

  actionBtn(label, run) {
    const btn = this.doc.createElement('button');
    btn.type = 'button';
    btn.className = 'ghost-btn sm';
    btn.textContent = label;
    btn.onclick = run;
    return btn;
  }

  edit(m) {
    this._aliasTouched = true;
    this.els.alias.value = m.alias;
    this.els.modelId.value = m.model_id;
    this.els.provider.value = m.provider;
    this.els.vision.checked = Boolean(m.vision);
    if (this.els.contextWindow) {
      this.els.contextWindow.value = String(
        m.context_window || DEFAULT_CONTEXT_WINDOW,
      );
    }
    for (const [key, rate] of [
      ['inputCost', m.input_cost_per_1m],
      ['outputCost', m.output_cost_per_1m],
      ['cachedCost', m.cached_input_cost_per_1m],
    ]) {
      const field = this.els[key];
      if (!field) {
        continue;
      }
      field.value = '';
      const cur = formatPrice(rate);
      field.placeholder = cur
        ? `当前 ${cur} / 1M（留空保留，填 0 清零）`
        : '未设置（留空不修改，填 0 清零）';
    }
    this.fillSelect(
      this.els.fallback,
      this.existingAliases().filter((a) => a !== m.alias),
      m.fallback || '',
      '无降级',
    );
    this.els.modelId.focus();
  }

  async loadRemote() {
    const prov = this.els.provider.value || '';
    this.setStatus('正在从网关拉取可选模型…');
    const r = await this.hooks.api(
      '/api/models/remote?provider=' + encodeURIComponent(prov),
    );
    const data = await r.json().catch(() => ({}));
    if (!r.ok || !data.ok) {
      this.setStatus('拉取失败: ' + (data.error || String(r.status)), true);
      return;
    }
    this.remoteModels = data.models || [];
    this.els.remoteBtn.textContent =
      '刷新网关列表 (' + String(this.remoteModels.length) + ')';
    this.renderRemoteList();
    this.openSuggest();
    this.setStatus(
      '已拉取 ' + String(this.remoteModels.length) +
        ' 个网关模型：可在下方列表点「＋ 添加」，或在输入框过滤选择。',
    );
  }

  async save() {
    const alias = this.els.alias.value.trim();
    const modelId = this.els.modelId.value.trim();
    if (!alias || !modelId) {
      this.setStatus('请填写别名和模型 ID', true);
      return;
    }
    const contextWindow = parseContextWindow(this.els.contextWindow?.value);
    if (contextWindow === null) {
      this.setStatus('上下文窗口需为不小于 1024 的整数（默认 970000）', true);
      return;
    }
    const payload = {
      model_id: modelId,
      provider: this.els.provider.value,
      vision: Boolean(this.els.vision.checked),
      fallback: this.els.fallback.value,
      context_window: contextWindow,
    };
    for (const [elKey, apiKey, label] of [
      ['inputCost', 'input_cost_per_1m', '输入单价'],
      ['outputCost', 'output_cost_per_1m', '输出单价'],
      ['cachedCost', 'cached_input_cost_per_1m', '缓存单价'],
    ]) {
      const parsed = readPricingField(this.els[elKey]?.value, label);
      if (parsed.error) {
        this.setStatus(parsed.error, true);
        return;
      }
      if (!parsed.skip) {
        payload[apiKey] = parsed.value;
      }
    }
    const r = await this.hooks.api(
      '/api/models/' + encodeURIComponent(alias),
      {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      },
    );
    const data = await r.json().catch(() => ({}));
    if (!r.ok || !data.ok) {
      this.setStatus('保存失败: ' + (data.error || String(r.status)), true);
      return;
    }
    this._aliasTouched = false;
    this.hooks.notify?.('已保存模型 ' + alias + ' (' + modelId + ')');
    this.hooks.onChanged?.(alias);
    await this.refresh();
  }

  async setDefault(alias) {
    const r = await this.hooks.api('/api/models/default', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ alias }),
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok || !data.ok) {
      this.setStatus('设置默认失败: ' + (data.error || String(r.status)), true);
      return;
    }
    this.hooks.notify?.('默认模型 → ' + alias);
    this.hooks.onChanged?.(alias);
    await this.refresh();
  }

  async remove(alias) {
    const r = await this.hooks.api(
      '/api/models/' + encodeURIComponent(alias),
      { method: 'DELETE' },
    );
    const data = await r.json().catch(() => ({}));
    if (!r.ok || !data.ok) {
      this.setStatus('删除失败: ' + (data.error || String(r.status)), true);
      return;
    }
    this.hooks.notify?.('已删除模型 ' + alias);
    this.hooks.onChanged?.('');
    await this.refresh();
  }
}
