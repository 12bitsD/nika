const DEFAULT_IDS = {
  overlay: 'modelCfgOverlay',
  list: 'modelCfgList',
  alias: 'modelCfgAlias',
  modelId: 'modelCfgId',
  provider: 'modelCfgProvider',
  vision: 'modelCfgVision',
  fallback: 'modelCfgFallback',
  remoteList: 'remoteModelList',
  status: 'modelCfgStatus',
  closeBtn: 'modelCfgCloseBtn',
  saveBtn: 'modelCfgSaveBtn',
  remoteBtn: 'modelCfgRemoteBtn',
};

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

export class ModelSettingsController {
  constructor(doc, els = {}, hooks = {}) {
    this.doc = doc;
    this.hooks = hooks;
    this.els = {};
    Object.entries(DEFAULT_IDS).forEach(([key, id]) => {
      this.els[key] = els[key] || doc.getElementById(id);
    });
    this.data = { default: '', models: [], providers: [] };
    this._aliasTouched = false;
    this.bind();
  }

  isOpen() {
    return !this.els.overlay.classList.contains('hidden');
  }

  bind() {
    this.els.closeBtn.onclick = () => this.close();
    this.els.saveBtn.onclick = () => {
      void this.save();
    };
    this.els.remoteBtn.onclick = () => {
      void this.loadRemote();
    };
    this.els.alias.addEventListener('input', () => {
      this._aliasTouched = true;
    });
    this.els.modelId.addEventListener('input', () => this.onModelIdInput());
    this.els.overlay.addEventListener('mousedown', (e) => {
      if (e.target === this.els.overlay) {
        this.close();
      }
    });
    this.els.overlay.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation?.();
        this.close();
      }
    });
  }

  setStatus(msg, isError = false) {
    this.els.status.textContent = msg;
    this.els.status.classList.toggle('err-text', isError);
  }

  existingAliases() {
    return (this.data.models || []).map((m) => m.alias);
  }

  onModelIdInput() {
    if (!this._aliasTouched) {
      this.els.alias.value = suggestAlias(
        this.els.modelId.value,
        this.existingAliases(),
      );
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

  async open() {
    this._aliasTouched = false;
    this.els.overlay.classList.remove('hidden');
    this.setStatus('正在加载模型配置…');
    await this.refresh();
    this.els.modelId.focus();
  }

  close() {
    this.els.overlay.classList.add('hidden');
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
    this.setStatus('保存后立即生效，无需重启；通过 /model 随时切换。');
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
    const tags = [
      m.alias + ' · ' + m.model_id,
      isDef ? '默认' : '',
      m.vision ? '视觉' : '',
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
    const dl = this.els.remoteList;
    dl.textContent = '';
    (data.models || []).forEach((id) => {
      const opt = this.doc.createElement('option');
      opt.value = id;
      dl.appendChild(opt);
    });
    this.setStatus(
      '已拉取 ' + String((data.models || []).length) +
        ' 个网关模型：在「模型 ID」输入框下拉选择或直接输入。',
    );
    this.els.modelId.focus();
  }

  async save() {
    const alias = this.els.alias.value.trim();
    const modelId = this.els.modelId.value.trim();
    if (!alias || !modelId) {
      this.setStatus('请填写别名和模型 ID', true);
      return;
    }
    const r = await this.hooks.api(
      '/api/models/' + encodeURIComponent(alias),
      {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          model_id: modelId,
          provider: this.els.provider.value,
          vision: Boolean(this.els.vision.checked),
          fallback: this.els.fallback.value,
        }),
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
