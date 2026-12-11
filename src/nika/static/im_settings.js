const IM_IDS = {
  panel: 'imCfgPanel',
  enabled: 'imEnabled',
  transport: 'imTransport',
  owner: 'imOwner',
  allowlist: 'imAllowlist',
  burstMs: 'imBurstMs',
  checks: 'imChecks',
  bridgeBadge: 'imBridgeBadge',
  homeLabel: 'imHomeLabel',
  homeClearBtn: 'imHomeClearBtn',
  saveBtn: 'imSaveBtn',
  status: 'imCfgStatus',
};

export function switchSettingsTab(doc, tab) {
  const active = ['model', 'im', 'skills', 'plugins'].includes(tab)
    ? tab
    : 'model';
  const panels = {
    model: 'modelCfgBody',
    im: 'imCfgPanel',
    skills: 'skillsCfgPanel',
    plugins: 'pluginsCfgPanel',
  };
  const tabs = {
    model: 'settingsTabModel',
    im: 'settingsTabIm',
    skills: 'settingsTabSkills',
    plugins: 'settingsTabPlugins',
  };
  Object.keys(panels).forEach((key) => {
    const selected = key === active;
    doc.getElementById(panels[key])?.classList.toggle('hidden', !selected);
    const tabEl = doc.getElementById(tabs[key]);
    tabEl?.classList.toggle('active', selected);
    tabEl?.setAttribute('aria-selected', selected ? 'true' : 'false');
  });
}

export class ImSettingsController {
  constructor(doc, els = {}, hooks = {}) {
    this.doc = doc;
    this.hooks = hooks;
    this.els = {};
    Object.entries(IM_IDS).forEach(([key, id]) => {
      this.els[key] = els[key] || doc.getElementById(id);
    });
    this.els.saveBtn.onclick = () => {
      void this.save();
    };
    this.els.homeClearBtn.onclick = () => {
      void this.clearHome();
    };
  }

  setStatus(msg, isError = false) {
    this.els.status.textContent = msg;
    this.els.status.classList.toggle('err-text', isError);
  }

  renderBridge(bridge) {
    const online = Boolean(bridge?.connected);
    const cards = Boolean(bridge?.card_actions_ready);
    let text = '○ 飞书未连接';
    if (online && cards) {
      text = '● 长连接已就绪 · 按钮可用';
    } else if (online) {
      text = '● 消息已连接 · 按钮回调缺失';
    }
    this.els.bridgeBadge.textContent = text;
    this.els.bridgeBadge.classList.toggle('err-text', !online || !cards);
  }

  renderChecks(checks) {
    const box = this.els.checks;
    box.textContent = '';
    (checks || []).forEach((c) => {
      const row = this.doc.createElement('div');
      row.className = 'im-check-row' + (c.ok ? ' ok' : ' fail');
      const head = this.doc.createElement('div');
      head.className = 'im-check-head';
      head.textContent = (c.ok ? '✓ ' : '! ') + c.label + ' — ' + c.detail;
      row.appendChild(head);
      if (!c.ok && c.hint) {
        const hint = this.doc.createElement('div');
        hint.className = 'im-check-hint';
        hint.textContent = c.hint;
        row.appendChild(hint);
      }
      box.appendChild(row);
    });
  }

  applyPayload(data) {
    const s = data.settings || {};
    this.els.enabled.checked = Boolean(s.enabled);
    this.els.transport.value = s.ws_transport || 'lark_cli_event';
    this.els.owner.value = s.owner_open_id || '';
    const extra = (s.allowlist || []).filter((x) => x !== s.owner_open_id);
    this.els.allowlist.value = extra.join(', ');
    this.els.burstMs.value = String(s.burst_window_ms ?? 800);
    this.els.homeLabel.textContent = s.home_channel_id
      ? '默认投递口：' + s.home_channel_id + '（飞书内发 /set-home 可改绑）'
      : '默认投递口：未绑定（在飞书目标会话发 /set-home 即可绑定）';
    this.els.homeClearBtn.classList.toggle('hidden', !s.home_channel_id);
    this.renderBridge(data.bridge);
    this.renderChecks(data.checks);
  }

  async load() {
    this.setStatus('正在检测飞书连接与事件订阅…');
    const r = await this.hooks.api('/api/im/status').catch(() => null);
    const data = r ? await r.json().catch(() => ({})) : {};
    if (!r || !r.ok || !data.ok) {
      const reason = data.error || String(r?.status || '网络错误');
      this.setStatus('加载失败: ' + reason, true);
      return;
    }
    this.applyPayload(data);
    this.setStatus('保存后立即热重连飞书桥，无需重启服务。');
  }

  async save() {
    const windowMs = Number.parseInt(this.els.burstMs.value || '800', 10);
    const r = await this.hooks.api('/api/im/config', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        enabled: Boolean(this.els.enabled.checked),
        ws_transport: this.els.transport.value,
        owner_open_id: this.els.owner.value.trim(),
        allowlist: this.els.allowlist.value,
        burst_enabled: windowMs > 0,
        burst_window_ms: Number.isNaN(windowMs) ? 800 : windowMs,
      }),
    }).catch(() => null);
    const data = r ? await r.json().catch(() => ({})) : {};
    if (!r || !r.ok || !data.ok) {
      const reason = data.error || String(r?.status || '网络错误');
      this.setStatus('保存失败: ' + reason, true);
      return;
    }
    this.applyPayload(data);
    this.setStatus('✓ 已保存并触发热重连，正在等待长连接就绪…');
    this.hooks.notify?.('飞书 IM 配置已保存并重连');
    setTimeout(() => {
      if (!this.els.panel.classList.contains('hidden')) {
        void this.load();
      }
    }, 2500);
  }

  async clearHome() {
    const r = await this.hooks.api('/api/im/home', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'clear' }),
    }).catch(() => null);
    const data = r ? await r.json().catch(() => ({})) : {};
    if (!r || !r.ok || !data.ok) {
      const reason = data.error || String(r?.status || '网络错误');
      this.setStatus('解绑失败: ' + reason, true);
      return;
    }
    this.applyPayload(data);
    this.setStatus('已解绑默认投递口。');
  }
}
