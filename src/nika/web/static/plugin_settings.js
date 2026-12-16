const PLUGIN_IDS = {
  source: 'pluginsSource',
  sourceList: 'pluginsSourceList',
  addBtn: 'pluginsAddBtn',
  status: 'pluginsStatus',
  list: 'pluginsList',
};
const HINT_CLASS = 'im-check-hint';
const DEFAULT_ROLES = ['main', 'coder', 'doc_research', 'eval', 'top_talent'];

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

export class PluginSettingsController {
  constructor(doc, els = {}, hooks = {}) {
    this.doc = doc;
    this.hooks = hooks;
    this.els = {};
    this._marketSeq = 0;
    this._inspectSeq = 0;
    Object.entries(PLUGIN_IDS).forEach(([key, id]) => {
      this.els[key] = els[key] || doc.getElementById(id);
    });
    this.els.addBtn.onclick = () => void this.addSource();
    this.els.sourceList.onchange = () => {
      if (this.els.sourceList.value) {
        void this.loadMarket(this.els.sourceList.value);
      }
    };
  }

  setStatus(text, isError = false) {
    this.els.status.textContent = text;
    this.els.status.classList.toggle('err-text', isError);
  }

  async request(url, options) {
    const response = await this.hooks.api(url, options).catch(() => null);
    const data = response ? await response.json().catch(() => ({})) : {};
    if (!response || !response.ok || data.ok === false) {
      throw new Error(data.error || `请求失败 (${response?.status || '网络'})`);
    }
    return data;
  }

  async addSource() {
    const source = this.els.source.value.trim();
    if (!source) {
      return;
    }
    this.els.addBtn.disabled = true;
    try {
      await this.request('/api/plugins/sources', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ source }),
      });
      await this.load(source);
    } catch (error) {
      this.setStatus(error.message, true);
    } finally {
      this.els.addBtn.disabled = false;
    }
  }

  async load(preferred = '') {
    const data = await this.request('/api/plugins/sources').catch((error) => {
      this.setStatus(error.message, true);
      return null;
    });
    if (!data) {
      return;
    }
    const sources = data.sources || [];
    this.els.sourceList.textContent = '';
    sources.forEach((source) => {
      const option = makeEl(this.doc, 'option', '', source);
      option.value = source;
      this.els.sourceList.appendChild(option);
    });
    const source = preferred || sources[0] || '';
    this.els.sourceList.value = source;
    if (source) {
      await this.loadMarket(source);
    } else {
      this.els.list.textContent = '';
      this.setStatus('请添加 format-1 市场索引地址或本地绝对路径。');
    }
  }

  renderPlugin(plugin) {
    const row = makeEl(this.doc, 'div', 'im-check-row');
    const title = `${plugin.title} · v${plugin.version}`;
    row.appendChild(makeEl(this.doc, 'div', 'im-check-head', title));
    row.appendChild(
      makeEl(this.doc, 'div', HINT_CLASS, plugin.description || plugin.name),
    );
    const button = makeEl(this.doc, 'button', 'ghost-btn sm', '检查兼容性');
    button.type = 'button';
    button.onclick = () => void this.inspect(plugin, row, button);
    row.appendChild(button);
    return row;
  }

  async loadMarket(source) {
    const seq = ++this._marketSeq;
    this.setStatus('正在读取市场…');
    try {
      const data = await this.request(
        '/api/plugins/market?source=' + encodeURIComponent(source),
      );
      if (seq !== this._marketSeq) {
        return;
      }
      this.els.list.textContent = '';
      (data.plugins || []).forEach((plugin) => {
        this.els.list.appendChild(this.renderPlugin(plugin));
      });
      this.setStatus(
        `${data.title} · ${data.plugins?.length || 0} 个插件；` +
          '检查过程不会执行插件代码。',
      );
    } catch (error) {
      if (seq === this._marketSeq) {
        this.setStatus(error.message, true);
      }
    }
  }

  _clearReview(row) {
    for (const old of [...(row.querySelectorAll?.('.plugin-review') || [])]) {
      old.remove?.();
    }
  }

  async inspect(plugin, row, button) {
    const seq = ++this._inspectSeq;
    this._clearReview(row);
    button.disabled = true;
    try {
      const source = this.els.sourceList.value;
      const data = await this.request('/api/plugins/inspect', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          source,
          name: plugin.name,
          version: plugin.version,
        }),
      });
      if (seq !== this._inspectSeq) {
        return;
      }
      this._clearReview(row);
      const box = makeEl(this.doc, 'div', 'plugin-review');
      box.appendChild(makeEl(this.doc, 'div', HINT_CLASS, data.summary));
      (data.warnings || []).forEach((warning) => {
        box.appendChild(makeEl(this.doc, 'div', HINT_CLASS, '⚠ ' + warning));
      });
      if (data.plan_id) {
        if (Array.isArray(data.command) && data.command.length) {
          box.appendChild(
            makeEl(
              this.doc,
              'div',
              HINT_CLASS,
              '将写入 config.toml 的命令：' +
                data.command.map((arg) => JSON.stringify(String(arg))).join(' '),
            ),
          );
        }
        if (Array.isArray(data.env_keys) && data.env_keys.length) {
          box.appendChild(
            makeEl(
              this.doc,
              'div',
              HINT_CLASS,
              '环境变量键（值不迁移，请自行配置）：' + data.env_keys.join(', '),
            ),
          );
        }
        const roleInputs = [];
        const rolesBox = makeEl(this.doc, 'div', 'skill-cfg-roles');
        for (const role of this.hooks.roles || DEFAULT_ROLES) {
          const label = makeEl(this.doc, 'label', 'skill-cfg-check');
          const cb = makeEl(this.doc, 'input');
          cb.type = 'checkbox';
          cb.checked = role === 'main';
          cb.dataset.role = role;
          roleInputs.push(cb);
          label.appendChild(cb);
          label.appendChild(makeEl(this.doc, 'span', '', ' ' + role));
          rolesBox.appendChild(label);
        }
        box.appendChild(rolesBox);
        const actions = makeEl(this.doc, 'div', 'model-cfg-foot');
        const cancel = makeEl(this.doc, 'button', 'ghost-btn sm', '取消');
        cancel.type = 'button';
        cancel.onclick = () => {
          void this.discardPlan(data.plan_id);
          this._clearReview(row);
        };
        const install = makeEl(
          this.doc,
          'button',
          'btn primary sm',
          '确认安装',
        );
        install.type = 'button';
        install.onclick = () => {
          const selected = roleInputs.filter((cb) => cb.checked).map((cb) => cb.dataset.role);
          if (!selected.length) {
            this.setStatus('请至少选择一个分身角色', true);
            return;
          }
          void this.install(data.plan_id, selected, install, box);
        };
        actions.append(cancel, install);
        box.appendChild(actions);
      }
      row.appendChild(box);
    } catch (error) {
      const box = makeEl(this.doc, 'div', 'plugin-review');
      box.appendChild(makeEl(this.doc, 'div', 'err-text', error.message));
      row.appendChild(box);
    } finally {
      button.disabled = false;
    }
  }

  async install(planId, roles = ['main'], button, box) {
    button.disabled = true;
    try {
      const data = await this.request('/api/plugins/install', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ plan_id: planId, roles }),
      });
      button.textContent = '已安装';
      const warnings = Array.isArray(data.warnings) ? data.warnings : [];
      if (box) {
        for (const cb of box.querySelectorAll?.('input') || []) {
          cb.disabled = true;
        }
        for (const warning of warnings) {
          box.appendChild(makeEl(this.doc, 'div', HINT_CLASS, '⚠ ' + warning));
        }
      }
      const warnSuffix = warnings.length ? ` 注意：${warnings.join('；')}` : '';
      this.setStatus(
        `安装完成：${data.destination}；新对话或重新加载后生效。${warnSuffix}`,
        warnings.length > 0,
      );
    } catch (error) {
      button.disabled = false;
      this.setStatus(error.message, true);
    }
  }

  async discardPlan(planId) {
    await this.request('/api/plugins/discard', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ plan_id: planId }),
    }).catch(() => null);
  }

  async discardAll() {
    await this.request('/api/plugins/discard', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    }).catch(() => null);
  }
}
