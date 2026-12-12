const CHECK_LABELS = {
  enabled: '启用开关',
  lark_cli_installed: 'lark-cli 已安装',
  lark_cli_bot_ready: 'lark-cli Bot 已就绪',
  lark_cli_event_ready: 'lark-cli 事件流已订阅',
  credentials_configured: '飞书应用凭据已配置',
  owner_bound: 'Owner Open ID 已绑定',
  bridge_ws_connected: '事件长连接已建立',
  oapi_sdk_installed: 'lark-oapi SDK 已安装',
  oapi_ws_connected: 'OAPI 长连接已连接',
  bridge_alive: '飞书桥存活',
};

function makeEl(doc, tag, cls, text) {
  const el = doc.createElement(tag);
  if (cls) el.className = cls;
  if (text !== undefined) el.textContent = text;
  return el;
}

function makeField(doc, labelText, input) {
  const label = makeEl(doc, 'label', 'field-label');
  label.appendChild(doc.createTextNode(labelText));
  label.appendChild(input);
  return label;
}

export class ImSettingsController {
  constructor(doc, hooks = {}) {
    this.doc = doc;
    this.hooks = hooks;
    this.root = null;
    this.els = {};
    this.statusData = null;
    this.dirty = false;
  }

  mount(container) {
    if (this.root) {
      if (container && this.root.parentNode !== container) {
        this.root.remove?.();
        container.appendChild(this.root);
      }
      return this.root;
    }
    const doc = this.doc;
    const root = makeEl(doc, 'div', 'im-cfg-panel model-cfg-form');
    root.setAttribute('data-im-panel', 'true');

    const enabled = makeEl(doc, 'input');
    enabled.type = 'checkbox';
    enabled.checked = true;
    enabled.setAttribute('data-im-field', 'enabled');
    const checkLabel = makeEl(doc, 'label', 'model-cfg-check');
    checkLabel.append(enabled, doc.createTextNode(' 启用飞书 IM'));
    root.appendChild(checkLabel);

    const bridgeBadge = makeEl(doc, 'span', 'im-badge is-off', '○ 飞书未连接');
    const status = makeEl(doc, 'div', 'muted model-cfg-status');
    status.setAttribute('role', 'status');
    status.textContent = '检测飞书连接与事件订阅…';
    const checks = makeEl(doc, 'div', 'im-checks');
    checks.setAttribute('aria-label', '飞书连接自检');
    const head = makeEl(doc, 'div', 'im-status-head');
    head.append(bridgeBadge, status);
    root.append(head, checks);

    const transport = makeEl(doc, 'select', 'text-input');
    transport.setAttribute('data-im-field', 'transport');
    for (const [val, label] of [
      ['lark_cli_event', 'lark-cli 事件流（推荐，支持按钮回调）'],
      ['lark_oapi', '官方 OAPI 长连接'],
    ]) {
      const opt = makeEl(doc, 'option', '', label);
      opt.value = val;
      transport.appendChild(opt);
    }

    const burstMs = makeEl(doc, 'input', 'text-input');
    burstMs.type = 'number';
    burstMs.min = '0';
    burstMs.max = '60000';
    burstMs.step = '100';
    burstMs.setAttribute('data-im-field', 'burstMs');

    const owner = makeEl(doc, 'input', 'text-input');
    owner.placeholder = 'ou_xxxxxxxxxxxxxxxx';
    owner.autocomplete = 'off';
    owner.setAttribute('data-im-field', 'owner');

    const allowlist = makeEl(doc, 'textarea', 'text-input im-allowlist');
    allowlist.rows = 3;
    allowlist.placeholder = 'ou_xxx, ou_yyy（逗号或换行分隔）';
    allowlist.setAttribute('data-im-field', 'allowlist');

    const grid = makeEl(doc, 'div', 'model-cfg-grid');
    grid.append(
      makeField(doc, '连接方式', transport),
      makeField(doc, '连发聚合窗口（毫秒）', burstMs),
      makeField(doc, 'Owner Open ID（主人）', owner),
      makeField(doc, '额外允许访问的 Open ID（白名单）', allowlist),
    );
    root.appendChild(grid);

    const homeLabel = makeEl(doc, 'span', 'muted im-home-label');
    const homeClearBtn = makeEl(doc, 'button', 'btn subtle sm hidden', '解绑投递口');
    homeClearBtn.type = 'button';
    const saveBtn = makeEl(doc, 'button', 'btn primary sm', '保存并重连');
    saveBtn.type = 'button';
    const actions = makeEl(doc, 'div', 'model-cfg-actions im-home-row');
    actions.append(homeLabel, homeClearBtn, saveBtn);
    root.appendChild(actions);

    this.root = root;
    this.els = {
      enabled,
      transport,
      owner,
      allowlist,
      burstMs,
      checks,
      bridgeBadge,
      status,
      saveBtn,
      homeLabel,
      homeClearBtn,
    };

    root.addEventListener?.('input', (ev) => {
      if (ev?.target?.getAttribute?.('data-im-field')) {
        this.dirty = true;
      }
    });
    root.addEventListener?.('change', (ev) => {
      if (ev?.target?.getAttribute?.('data-im-field')) {
        this.dirty = true;
      }
    });
    saveBtn.onclick = () => {
      void this.save();
    };
    homeClearBtn.onclick = () => {
      void this.clearHome();
    };
    if (container) {
      container.appendChild(root);
    }
    return root;
  }

  summary() {
    const s = this.statusData?.settings || {};
    const bridge = this.statusData?.bridge || {};
    return {
      enabled: Boolean(s.enabled),
      connected: Boolean(bridge.connected),
      home: String(s.home_channel_id || ''),
    };
  }

  setStatus(text, isError = false) {
    if (!this.els.status) return;
    this.els.status.textContent = text;
    this.els.status.classList.toggle('is-error', Boolean(isError));
  }

  renderChecks(checks) {
    if (!this.els.checks) return;
    const box = this.els.checks;
    box.replaceChildren();
    for (const c of Array.isArray(checks) ? checks : []) {
      const row = makeEl(
        this.doc,
        'div',
        `im-check ${c.ok ? 'is-ok' : 'is-bad'}`,
      );
      row.appendChild(
        makeEl(this.doc, 'span', 'im-check-name', CHECK_LABELS[c.id] || c.id),
      );
      row.appendChild(makeEl(this.doc, 'span', 'im-check-detail', c.detail || ''));
      box.appendChild(row);
    }
  }

  applyPayload(data, { quiet = false } = {}) {
    this.statusData = data || {};
    const s = data?.settings || {};
    const bridge = data?.bridge || {};
    if (!this.root) {
      this.hooks.onStatus?.(this.summary());
      return;
    }
    if (!this.dirty) {
      this.els.enabled.checked = Boolean(s.enabled);
      this.els.transport.value = s.ws_transport || 'lark_cli_event';
      this.els.owner.value = s.owner_open_id || '';
      this.els.allowlist.value = Array.isArray(s.allowlist)
        ? s.allowlist.join('\n')
        : '';
      this.els.burstMs.value = String(s.burst_window_ms ?? 1200);
    }
    let text = '○ 飞书未连接';
    if (!s.enabled) {
      text = '飞书 IM 已停用';
    } else if (bridge.connected) {
      const modeLabel = bridge.mode === 'lark_oapi' ? 'OAPI 长连接' : 'lark-cli 事件流';
      text = bridge.action_card_ready
        ? `● ${modeLabel}已就绪 · 按钮可用`
        : `● ${modeLabel}已连接`;
    }
    this.els.bridgeBadge.textContent = text;
    this.els.bridgeBadge.classList.toggle('is-on', Boolean(bridge.connected));
    this.els.bridgeBadge.classList.toggle('is-off', !bridge.connected);
    this.els.homeLabel.textContent = s.home_channel_id
      ? `默认投递口：${s.home_channel_id}（飞书内发 /set-home 可改绑）`
      : '默认投递口：未绑定（在飞书目标会话发 /set-home 即可绑定）';
    this.els.homeClearBtn.classList.toggle('hidden', !s.home_channel_id);
    this.renderChecks(data?.checks || []);
    this.hooks.onStatus?.(this.summary());
  }

  async load({ quiet = false } = {}) {
    if (!quiet) {
      this.setStatus('正在检测飞书连接与事件订阅…');
    }
    const r = await this.hooks.api('/api/im/status').catch(() => null);
    const data = r ? await r.json().catch(() => ({})) : {};
    if (!r || !r.ok || !data.ok) {
      if (!quiet) {
        this.setStatus(`检测失败：${data.error || '无法连接服务'}`, true);
      }
      return null;
    }
    this.applyPayload(data, { quiet });
    return data;
  }

  async save() {
    if (!this.root) return;
    const allowlist = this.els.allowlist.value
      .split(/[\s,，]+/)
      .map((x) => x.trim())
      .filter(Boolean);
    this.setStatus('正在保存并重连飞书桥…');
    const r = await this.hooks.api('/api/im/config', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        enabled: this.els.enabled.checked,
        ws_transport: this.els.transport.value,
        owner_open_id: this.els.owner.value.trim(),
        allowlist,
        burst_window_ms: Number(this.els.burstMs.value || 1200),
      }),
    }).catch(() => null);
    const data = r ? await r.json().catch(() => ({})) : {};
    if (!r || !r.ok || !data.ok) {
      const reason = data.error || String(r?.status || '网络错误');
      this.setStatus('保存失败: ' + reason, true);
      this.hooks.notify?.('飞书 IM 配置保存失败: ' + reason);
      return;
    }
    this.dirty = false;
    this.applyPayload(data);
    this.setStatus('保存后立即热重连飞书桥，无需重启服务。');
    this.hooks.notify?.('飞书 IM 配置已保存并重连');
  }

  async clearHome() {
    this.setStatus('正在解绑默认投递口…');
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
