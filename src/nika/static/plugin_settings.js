const PLUGIN_IDS = {
  source: 'pluginsSource',
  sourceList: 'pluginsSourceList',
  addBtn: 'pluginsAddBtn',
  status: 'pluginsStatus',
  list: 'pluginsList',
};
const HINT_CLASS = 'im-check-hint';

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
    this.setStatus('正在读取市场…');
    try {
      const data = await this.request(
        '/api/plugins/market?source=' + encodeURIComponent(source),
      );
      this.els.list.textContent = '';
      (data.plugins || []).forEach((plugin) => {
        this.els.list.appendChild(this.renderPlugin(plugin));
      });
      this.setStatus(
        `${data.title} · ${data.plugins?.length || 0} 个插件；` +
          '检查过程不会执行插件代码。',
      );
    } catch (error) {
      this.setStatus(error.message, true);
    }
  }

  async inspect(plugin, row, button) {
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
      row.appendChild(makeEl(this.doc, 'div', HINT_CLASS, data.summary));
      (data.warnings || []).forEach((warning) => {
        row.appendChild(makeEl(this.doc, 'div', HINT_CLASS, '⚠ ' + warning));
      });
      if (data.plan_id) {
        const install = makeEl(
          this.doc,
          'button',
          'btn primary sm',
          '安装到 main',
        );
        install.type = 'button';
        install.onclick = () => void this.install(data.plan_id, install);
        row.appendChild(install);
      }
    } catch (error) {
      row.appendChild(makeEl(this.doc, 'div', 'err-text', error.message));
    } finally {
      button.disabled = false;
    }
  }

  async install(planId, button) {
    button.disabled = true;
    try {
      const data = await this.request('/api/plugins/install', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ plan_id: planId, roles: ['main'] }),
      });
      button.textContent = '已安装';
      this.setStatus(`安装完成：${data.destination}；新对话或重新加载后生效。`);
    } catch (error) {
      button.disabled = false;
      this.setStatus(error.message, true);
    }
  }
}
