const DEFAULT_CONTEXT_WINDOW = 970000;
const CHATGPT_CONTEXT_WINDOW = 272000;
const CHATGPT_USAGE_URL = 'https://chatgpt.com/settings/usage';

const DEFAULT_IDS = {
  overlay: 'modelCfgOverlay',
  body: 'modelCfgBody',
  status: 'modelCfgStatus',
  closeBtn: 'modelCfgCloseBtn',
  list: 'modelCfgList',
  modelCount: 'mcModelCount',
  modelFilter: 'mcModelFilter',
  addModelBtn: 'mcAddModelBtn',
  pickerPanel: 'mcPickerPanel',
  pickerCloseBtn: 'mcPickerCloseBtn',
  connChips: 'mcConnChips',
  remoteFilter: 'mcRemoteFilter',
  remoteSection: 'modelCfgRemoteSection',
  remoteList: 'modelCfgRemoteList',
  remoteBtn: 'modelCfgRemoteBtn',
  advancedDetails: 'mcAdvancedDetails',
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
  saveBtn: 'modelCfgSaveBtn',
  addProviderBtn: 'mcAddProviderBtn',
  providerForm: 'mcProviderForm',
  providerFormTitle: 'mcProviderFormTitle',
  providerCancelBtn: 'mcProviderCancelBtn',
  providerPreset: 'mcProviderPreset',
  providerName: 'mcProviderName',
  providerBaseUrl: 'mcProviderBaseUrl',
  providerApiKey: 'mcProviderApiKey',
  providerStatus: 'mcProviderStatus',
  providerSaveBtn: 'mcProviderSaveBtn',
  providerList: 'mcProviderList',
  chatgptDot: 'mcChatgptDot',
  chatgptBadge: 'mcChatgptBadge',
  chatgptDesc: 'mcChatgptDesc',
  chatgptActions: 'mcChatgptActions',
  chatgptNotice: 'mcChatgptNotice',
  chatgptNoticeClose: 'mcChatgptNoticeClose',
  chatgptWaiting: 'mcChatgptWaiting',
  chatgptWaitingText: 'mcChatgptWaitingText',
  chatgptReopenBtn: 'mcChatgptReopenBtn',
  chatgptCancelBtn: 'mcChatgptCancelBtn',
  chatgptPasteDetails: 'mcChatgptPasteDetails',
  chatgptCallbackUrl: 'mcChatgptCallbackUrl',
  chatgptCompleteBtn: 'mcChatgptCompleteBtn',
  defaultModelSelect: 'mcDefaultModelSelect',
  dreamingSelect: 'dreamingModelSelect',
  dreamingSaveBtn: 'dreamingModelSaveBtn',
  dreamingCurrent: 'dreamingModelCurrent',
  routesGrid: 'mcRoutesGrid',
};

const PROVIDER_PRESETS = {
  'openai-responses': {
    protocol: 'openai-responses',
    baseUrl: 'https://api.openai.com/v1',
    name: 'openai',
  },
  openai: {
    protocol: 'openai',
    baseUrl: 'https://api.openai.com/v1',
    name: 'openai-chat',
  },
  anthropic: {
    protocol: 'anthropic',
    baseUrl: 'https://api.anthropic.com',
    name: 'anthropic',
  },
  custom: { protocol: 'openai', baseUrl: '', name: 'custom' },
};

const SPECIALIST_LABELS = {
  main: '主助理 (main)',
  coder: '编码 (coder)',
  eval: '评审 (eval)',
  doc_research: '调研 (doc_research)',
  top_talent: '研究 (top_talent)',
  dreaming: '记忆整理 (dreaming)',
};

export function formatContextWindow(value) {
  const n = Number(value) || DEFAULT_CONTEXT_WINDOW;
  if (n >= 1000000 && n % 1000000 === 0) {
    return String(n / 1000000) + 'M';
  }
  if (n >= 1000 && n % 1000 === 0) {
    return String(n / 1000) + 'K';
  }
  return String(n);
}

export function parseContextWindow(raw) {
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

export function protocolLabel(protocol) {
  const p = String(protocol || '').toLowerCase();
  if (p === 'openai-responses' || p === 'responses') return 'Responses';
  if (p === 'anthropic') return 'Anthropic';
  return 'Chat Completions';
}

export function providerHost(baseUrl) {
  try {
    return new URL(String(baseUrl || '')).host || String(baseUrl || '');
  } catch {
    return String(baseUrl || '');
  }
}

export function presetValues(preset) {
  return PROVIDER_PRESETS[preset] || PROVIDER_PRESETS.custom;
}

export function specialistLabel(role) {
  const key = String(role || '');
  return SPECIALIST_LABELS[key] || key;
}

export function filterModelDetails(details, query) {
  const q = String(query || '').trim().toLowerCase();
  const list = Array.isArray(details) ? details : [];
  if (!q) return list;
  return list.filter((d) => {
    const id = String(d.id || '').toLowerCase();
    const name = String(d.display_name || '').toLowerCase();
    return id.includes(q) || name.includes(q);
  });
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

const SETTINGS_TABS = [
  { key: 'model', tabId: 'settingsTabModel', panelId: 'modelCfgBody' },
  { key: 'skills', tabId: 'settingsTabSkills', panelId: 'skillsCfgPanel' },
  { key: 'plugins', tabId: 'settingsTabPlugins', panelId: 'pluginsCfgPanel' },
];

export function switchSettingsTab(doc, tab) {
  const active = SETTINGS_TABS.some((t) => t.key === tab) ? tab : 'model';
  doc.getElementById('modelCfgOverlay')?.setAttribute('data-active-tab', active);
  for (const { key, tabId, panelId } of SETTINGS_TABS) {
    const selected = key === active;
    doc.getElementById(panelId)?.classList.toggle('hidden', !selected);
    const btn = doc.getElementById(tabId);
    btn?.classList.toggle('active', selected);
    btn?.setAttribute('aria-selected', selected ? 'true' : 'false');
    btn?.setAttribute('tabindex', selected ? '0' : '-1');
    if (btn) {
      btn.tabIndex = selected ? 0 : -1;
    }
  }
}

export function bindSettingsTabs(doc, openTab) {
  // Navigate only across tab buttons actually mounted in the document.
  const tabs = SETTINGS_TABS.filter(({ tabId }) => doc.getElementById(tabId));
  tabs.forEach(({ key, tabId }, idx) => {
    const btn = doc.getElementById(tabId);
    btn.onclick = () => openTab(key);
    btn.addEventListener?.('keydown', (e) => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) {
        return;
      }
      e.preventDefault?.();
      let next = idx;
      if (e.key === 'Home') {
        next = 0;
      } else if (e.key === 'End') {
        next = tabs.length - 1;
      } else {
        const step = e.key === 'ArrowRight' ? 1 : -1;
        next = (idx + step + tabs.length) % tabs.length;
      }
      const target = tabs[next];
      openTab(target.key);
      doc.getElementById(target.tabId)?.focus?.();
    });
  });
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
    this.providerList = [];
    this.chatgpt = {
      connected: false,
      email: '',
      plan_usage_enabled: false,
      login_status: 'idle',
    };
    this.routes = [];
    this.remoteModels = [];
    this.remoteDetails = [];
    this.pickerProvider = '';
    this.editingProvider = '';
    this._providerNameTouched = false;
    this._aliasTouched = false;
    this._suggestIndex = 0;
    this._pollTimer = null;
    this._authorizeUrl = '';
    this._planNoticeVisible = false;
    this._testStates = new Map();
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
    this.els.addModelBtn.onclick = () => {
      void this.openModelPicker();
    };
    this.els.pickerCloseBtn.onclick = () => this.closeModelPicker();
    this.els.modelFilter?.addEventListener('input', () => this.renderList());
    this.els.remoteFilter?.addEventListener('input', () => this.renderRemoteList());
    this.els.addProviderBtn.onclick = () => this.openProviderForm();
    this.els.providerCancelBtn.onclick = () => this.closeProviderForm();
    this.els.providerSaveBtn.onclick = () => {
      void this.saveProvider();
    };
    this.els.providerPreset?.addEventListener('change', () => this.onProviderPreset());
    this.els.providerName?.addEventListener('input', () => {
      this._providerNameTouched = true;
    });
    this.els.chatgptReopenBtn.onclick = () => this.reopenAuthorize();
    this.els.chatgptCancelBtn.onclick = () => {
      void this.cancelChatgptLogin();
    };
    this.els.chatgptCompleteBtn.onclick = () => {
      void this.completeChatgptCallback();
    };
    this.els.chatgptNoticeClose.onclick = () => {
      this._planNoticeVisible = false;
      this.els.chatgptNotice.classList.add('hidden');
    };
    this.els.defaultModelSelect?.addEventListener('change', () => {
      const alias = this.els.defaultModelSelect.value;
      if (alias) void this.setDefault(alias);
    });
    if (this.els.dreamingSaveBtn) {
      this.els.dreamingSaveBtn.onclick = () => {
        void this.saveDreamingModel();
      };
    }
    this.els.dreamingSelect?.addEventListener('change', () => {
      this.els.dreamingSaveBtn?.classList.remove('hidden');
    });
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
    e.stopPropagation();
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
    const raw = this.els.modelId.value;
    const q = raw.toLowerCase().trim();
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
    this._suggestIndex = 0;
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
    const raw = this.els.modelId.value;
    const values = this.suggestValues();
    values.forEach((id, i) => {
      const isCustom = !this.remoteModels.includes(id);
      const row = this.doc.createElement('div');
      row.className =
        'model-cfg-suggest-item' +
        (isCustom ? ' custom' : '') +
        (i === this._suggestIndex ? ' active' : '');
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
    const detail = this.remoteDetails.find((d) => d.id === id);
    if (detail) {
      if (detail.context_window && this.els.contextWindow) {
        this.els.contextWindow.value = String(detail.context_window);
      }
      this.els.vision.checked = Boolean(detail.vision);
    }
    this.syncAlias();
    this.closeSuggest();
  }

  moveSuggest(delta) {
    const count = this.els.suggest.children.length;
    if (!count) {
      return;
    }
    this._suggestIndex =
      (this._suggestIndex + delta + count) % count;
    this.renderSuggest();
    this.els.suggest.children[this._suggestIndex].scrollIntoView?.({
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
      const active = this.els.suggest.children[this._suggestIndex];
      if (active) this.pickRemote(active.dataset.value || active.textContent);
    } else if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      this.closeSuggest();
    }
  }

  fillSelect(sel, values, current, emptyLabel = '') {
    if (!sel) return;
    sel.textContent = '';
    if (emptyLabel) {
      const opt = this.doc.createElement('option');
      opt.value = '';
      opt.textContent = emptyLabel;
      sel.appendChild(opt);
    }
    values.forEach((v) => {
      const opt = this.doc.createElement('option');
      opt.value = typeof v === 'string' ? v : v.value;
      opt.textContent = typeof v === 'string' ? v : v.label;
      sel.appendChild(opt);
    });
    sel.value = current;
  }

  openTab(tab = 'model') {
    return this.open(tab);
  }

  async open(tab = 'model') {
    this._aliasTouched = false;
    this.hooks.onTabChange?.(tab);
    this.els.overlay.classList.remove('hidden');
    this.setStatus('正在加载模型与连接…');
    await this.refresh();
    if (!this.isOpen()) return;
    this.setStatus('保存后立即生效，无需重启；通过 /model 随时切换。');
    if (this.chatgpt.login_status === 'waiting') {
      this.startPolling();
    }
    (this.els.modelFilter || this.els.addModelBtn)?.focus?.();
  }

  close() {
    this.stopPolling(true);
    this.closeSuggest();
    this.els.overlay.classList.add('hidden');
    this.hooks.onClose?.();
    this.hooks.focusComposer?.();
  }

  async refresh() {
    const role = this.hooks.getSpecialist?.() || 'main';
    const [modelsRes, provRes, authRes, routesRes] = await Promise.all([
      this.hooks.api('/api/models?specialist=' + encodeURIComponent(role)),
      this.hooks.api('/api/providers').catch(() => null),
      this.hooks.api('/api/auth/chatgpt').catch(() => null),
      this.hooks.api('/api/models/routes').catch(() => null),
    ]);
    const data = await modelsRes.json().catch(() => ({}));
    if (!modelsRes.ok || !data.ok) {
      this.setStatus('加载失败: ' + (data.error || String(modelsRes.status)), true);
      return;
    }
    this.data = data;
    const provData = provRes && provRes.ok ? await provRes.json().catch(() => null) : null;
    this.providerList = Array.isArray(provData)
      ? provData
      : (data.providers || []).map((p) => ({
          name: p.name,
          protocol: p.protocol || 'openai',
          base_url: p.base_url || '',
          auth_mode: p.auth === 'chatgpt' ? 'chatgpt' : 'api_key',
          has_api_key: Boolean(p.has_api_key),
          connected: Boolean(p.has_api_key),
          source: 'config',
          editable: p.auth !== 'chatgpt',
        }));
    const authData = authRes && authRes.ok ? await authRes.json().catch(() => null) : null;
    if (authData && typeof authData.connected === 'boolean') {
      const prevWaiting = this.chatgpt.login_status === 'waiting';
      this.chatgpt = {
        connected: authData.connected,
        email: authData.email || '',
        plan_usage_enabled: Boolean(authData.plan_usage_enabled),
        login_status: authData.login_status || 'idle',
      };
      if (prevWaiting && authData.connected) {
        this._planNoticeVisible = true;
        this.stopPolling(false);
      }
    }
    const routesData = routesRes && routesRes.ok ? await routesRes.json().catch(() => null) : null;
    this.routes = Array.isArray(routesData?.routes) ? routesData.routes : [];

    this.applyCatalog(data);
    this.renderChatgpt();
    this.renderProviders();
    this.renderConnChips();
    if (!this.renderDreamingFromRoute()) {
      await this.refreshDreamingModel();
    }
  }

  applyCatalog(data) {
    if (!data || !Array.isArray(data.models)) return;
    this.data = data;
    const defAlias = data.default || '';
    this.routes = (this.routes || []).map((r) => {
      if (r.alias) return r;
      const effective = defAlias || r.configured_alias || '';
      const entry = (data.models || []).find((m) => m.alias === effective);
      return {
        ...r,
        effective_alias: effective,
        model_id: entry ? entry.model_id : '',
      };
    });
    this.renderConnChips();
    this.renderList();
    this.renderRemoteList();
    this.renderDefaultSelect();
    this.renderRoutes();
    this.renderDreamingFromRoute();
    const providers = (data.providers || []).map((p) => p.name);
    const provCur = this.els.provider.value || providers[0] || '';
    this.fillSelect(this.els.provider, providers, provCur);
  }

  // ---------- Section 1: ChatGPT & API connections ----------

  openExternal(url) {
    if (this.hooks.openWindow) {
      this.hooks.openWindow(url);
    } else if (typeof window !== 'undefined' && window.open) {
      window.open(url, '_blank', 'noopener');
    }
  }

  confirmAction(message) {
    if (this.hooks.confirm) return Boolean(this.hooks.confirm(message));
    if (typeof window !== 'undefined' && window.confirm) {
      return window.confirm(message);
    }
    return true;
  }

  renderChatgpt() {
    const st = this.chatgpt;
    const waiting = st.login_status === 'waiting';
    const dot = this.els.chatgptDot;
    dot.className = 'mc-dot' + (st.connected ? (st.plan_usage_enabled ? ' ok' : ' warn') : '');
    this.els.chatgptBadge.classList.toggle(
      'hidden',
      !(st.connected && st.plan_usage_enabled),
    );
    this.els.chatgptWaiting.classList.toggle('hidden', !waiting);
    this.els.chatgptNotice.classList.toggle(
      'hidden',
      !(this._planNoticeVisible && st.connected && st.plan_usage_enabled),
    );
    const actions = this.els.chatgptActions;
    actions.textContent = '';

    if (st.connected && st.plan_usage_enabled) {
      this.els.chatgptDesc.textContent = '已连接 ' + (st.email || 'ChatGPT 账号');
      actions.append(
        this.actionBtn('添加模型', () => {
          void this.openModelPicker('chatgpt');
        }, 'btn subtle sm'),
        this.actionBtn('管理用量 ↗', () => this.openExternal(CHATGPT_USAGE_URL)),
        this.actionBtn('断开', () => {
          if (this.confirmAction('确定断开 ChatGPT 账号连接？已保存的 ChatGPT 模型将无法继续调用。')) {
            void this.logoutChatgpt();
          }
        }),
      );
      return;
    }
    if (st.connected) {
      this.els.chatgptDesc.textContent =
        '已登录 ' + (st.email || 'ChatGPT 账号') + '，但尚未授权使用 ChatGPT 套餐额度';
      actions.append(
        this.actionBtn('开启套餐授权', () => {
          void this.startChatgptLogin(true);
        }, 'btn primary sm'),
        this.actionBtn('断开', () => {
          if (this.confirmAction('确定断开 ChatGPT 账号连接？')) {
            void this.logoutChatgpt();
          }
        }),
      );
      return;
    }
    this.els.chatgptDesc.textContent = waiting
      ? '已打开授权页面，请在浏览器中完成 ChatGPT 登录'
      : '直接登录 ChatGPT，使用 Plus / Pro / Business 套餐额度跑模型';
    if (!waiting) {
      const loginBtn = this.doc.createElement('button');
      loginBtn.type = 'button';
      loginBtn.id = 'mcChatgptLoginBtn';
      loginBtn.className = 'btn primary sm';
      loginBtn.textContent = 'Continue with ChatGPT';
      loginBtn.onclick = () => {
        void this.startChatgptLogin(false);
      };
      actions.appendChild(loginBtn);
    }
  }

  startPolling() {
    this.stopPolling(false);
    const setInt = this.hooks.setInterval || globalThis.setInterval;
    this._pollTimer = setInt(() => {
      void this.pollChatgptStatus();
    }, 1500);
  }

  stopPolling(notifyCancel = false) {
    if (this._pollTimer !== null) {
      const clearInt = this.hooks.clearInterval || globalThis.clearInterval;
      clearInt(this._pollTimer);
      this._pollTimer = null;
    }
    if (notifyCancel && this.chatgpt.login_status === 'waiting') {
      this.chatgpt.login_status = 'idle';
      this.hooks.api('/api/auth/chatgpt/login/cancel', { method: 'POST' }).catch(() => {});
    }
  }

  async startChatgptLogin(forceConsent = false) {
    this.setStatus('正在发起 ChatGPT 授权…');
    try {
      const r = await this.hooks.api('/api/auth/chatgpt/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ force_consent: Boolean(forceConsent) }),
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok || !data.ok) {
        this.setStatus('发起登录失败: ' + (data.error || String(r.status)), true);
        return;
      }
      this._authorizeUrl = data.authorize_url || '';
      this.chatgpt.login_status = 'waiting';
      this.els.chatgptWaitingText.textContent = '等待浏览器授权…';
      this.renderChatgpt();
      this.openExternal(this._authorizeUrl);
      this.startPolling();
      this.setStatus('请在浏览器中完成 ChatGPT 授权；远程部署可展开下方粘贴回调链接。');
    } catch (err) {
      this.setStatus('发起登录失败: ' + err.message, true);
    }
  }

  reopenAuthorize() {
    if (this._authorizeUrl) this.openExternal(this._authorizeUrl);
  }

  async pollChatgptStatus() {
    try {
      const r = await this.hooks.api('/api/auth/chatgpt/login/status');
      const data = await r.json().catch(() => ({}));
      if (!r.ok || !data.ok) return;
      if (data.status === 'waiting') return;
      this.stopPolling(false);
      if (data.status === 'connected') {
        this._planNoticeVisible = true;
        this.setStatus('ChatGPT 已连接');
        await this.refresh();
      } else if (data.status === 'error') {
        this.chatgpt.login_status = 'error';
        this.els.chatgptWaiting.classList.remove('hidden');
        this.els.chatgptWaitingText.textContent = '授权失败: ' + (data.error || '请重试');
        this.setStatus('ChatGPT 授权失败: ' + (data.error || '未知错误'), true);
      } else {
        this.chatgpt.login_status = 'idle';
        this.renderChatgpt();
      }
    } catch {
      // Keep polling across transient network errors while modal is open.
    }
  }

  async completeChatgptCallback() {
    const callbackUrl = String(this.els.chatgptCallbackUrl.value || '').trim();
    if (!callbackUrl) {
      this.setStatus('请粘贴浏览器地址栏中的完整回调链接', true);
      return;
    }
    this.els.chatgptWaitingText.textContent = '正在完成登录…';
    try {
      const r = await this.hooks.api('/api/auth/chatgpt/login/complete', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ callback_url: callbackUrl }),
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok || !data.ok) {
        this.els.chatgptWaitingText.textContent = '登录失败: ' + (data.error || '请检查链接');
        this.setStatus('完成登录失败: ' + (data.error || String(r.status)), true);
        return;
      }
      this.stopPolling(false);
      this.els.chatgptCallbackUrl.value = '';
      this._planNoticeVisible = true;
      this.setStatus('ChatGPT 已连接');
      await this.refresh();
    } catch (err) {
      this.setStatus('完成登录失败: ' + err.message, true);
    }
  }

  async cancelChatgptLogin() {
    this.stopPolling(false);
    await this.hooks.api('/api/auth/chatgpt/login/cancel', { method: 'POST' }).catch(() => null);
    this.chatgpt.login_status = 'idle';
    this.els.chatgptWaiting.classList.add('hidden');
    this.renderChatgpt();
    this.setStatus('已取消 ChatGPT 登录');
  }

  async logoutChatgpt() {
    this.stopPolling(false);
    const r = await this.hooks.api('/api/auth/chatgpt/logout', { method: 'POST' });
    const data = await r.json().catch(() => ({}));
    if (!r.ok || !data.ok) {
      this.setStatus('断开失败: ' + (data.error || String(r.status)), true);
      return;
    }
    this._planNoticeVisible = false;
    const hint = data.revocation_confirmed === false && data.message
      ? ' · ' + data.message
      : '';
    this.hooks.onChanged?.('');
    await this.refresh();
    this.setStatus('已断开 ChatGPT 连接' + hint);
  }

  onProviderPreset() {
    const preset = presetValues(this.els.providerPreset.value);
    if (this.els.providerPreset.value !== 'custom') {
      this.els.providerBaseUrl.value = preset.baseUrl;
    }
    if (!this._providerNameTouched && !this.editingProvider) {
      const existing = this.providerList.map((p) => p.name);
      let candidate = preset.name;
      for (let i = 2; existing.includes(candidate) && i < 50; i += 1) {
        candidate = preset.name + '-' + String(i);
      }
      this.els.providerName.value = candidate;
    }
  }

  openProviderForm(provider = null) {
    this.editingProvider = provider ? provider.name : '';
    this._providerNameTouched = Boolean(provider);
    this.els.providerForm.classList.remove('hidden');
    this.els.providerFormTitle.textContent = provider
      ? '设置连接 · ' + provider.name
      : '添加 API 连接';
    this.els.providerStatus.textContent = provider
      ? '留空 API Key 则保留已保存的密钥'
      : '';
    this.els.providerApiKey.value = '';
    this.els.providerName.disabled = Boolean(provider);
    if (provider) {
      const proto = provider.protocol === 'responses' ? 'openai-responses' : provider.protocol;
      const known = PROVIDER_PRESETS[proto];
      const isDefaultUrl = known && known.baseUrl === provider.base_url;
      this.els.providerPreset.value = isDefaultUrl ? proto : 'custom';
      this.els.providerName.value = provider.name;
      this.els.providerBaseUrl.value = provider.base_url || '';
    } else {
      this.els.providerPreset.value = 'openai-responses';
      this.els.providerName.value = '';
      this.onProviderPreset();
    }
    this.els.providerBaseUrl.focus?.();
  }

  closeProviderForm() {
    this.els.providerForm.classList.add('hidden');
    this.els.providerApiKey.value = '';
    this.editingProvider = '';
  }

  async saveProvider() {
    const name = String(this.els.providerName.value || '').trim();
    const baseUrl = String(this.els.providerBaseUrl.value || '').trim();
    const apiKey = String(this.els.providerApiKey.value || '').trim();
    if (!name || !baseUrl) {
      this.els.providerStatus.textContent = '请填写名称和 Base URL';
      return;
    }
    const preset = presetValues(this.els.providerPreset.value);
    const existing = this.providerList.find((p) => p.name === name);
    const protocol = this.editingProvider && this.els.providerPreset.value === 'custom'
      ? (existing?.protocol || 'openai')
      : preset.protocol;
    const payload = { protocol, base_url: baseUrl };
    if (apiKey) payload.api_key = apiKey;
    this.els.providerSaveBtn.disabled = true;
    try {
      const r = await this.hooks.api('/api/providers/' + encodeURIComponent(name), {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok || !data.ok) {
        this.els.providerStatus.textContent = '保存失败: ' + (data.error || String(r.status));
        return;
      }
      this.closeProviderForm();
      this.setStatus('已保存连接 ' + name);
      this.hooks.onChanged?.('');
      await this.refresh();
    } finally {
      this.els.providerSaveBtn.disabled = false;
    }
  }

  async removeProvider(name) {
    const r = await this.hooks.api('/api/providers/' + encodeURIComponent(name), {
      method: 'DELETE',
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok || !data.ok) {
      this.setStatus('删除连接失败: ' + (data.error || String(r.status)), true);
      return;
    }
    this.setStatus('已删除连接 ' + name);
    this.hooks.onChanged?.('');
    await this.refresh();
  }

  renderProviders() {
    const list = this.els.providerList;
    if (!list) return;
    list.textContent = '';
    const apiProviders = this.providerList.filter((p) => p.auth_mode !== 'chatgpt' && p.name !== 'chatgpt');
    if (!apiProviders.length) {
      const empty = this.doc.createElement('div');
      empty.className = 'mc-empty';
      empty.textContent = '还没有 API 连接。点击右上角「+ 添加 API 连接」填入 Base URL 与 API Key。';
      list.appendChild(empty);
      return;
    }
    apiProviders.forEach((p) => {
      const row = this.doc.createElement('div');
      row.className = 'mc-provider-row';
      row.dataset.provider = p.name;
      const main = this.doc.createElement('div');
      main.className = 'mc-conn-main';
      const titleRow = this.doc.createElement('div');
      titleRow.className = 'mc-conn-title-row';
      const dot = this.doc.createElement('span');
      dot.className = 'mc-dot' + (p.has_api_key ? ' ok' : ' warn');
      const title = this.doc.createElement('span');
      title.className = 'mc-conn-title';
      title.textContent = p.name;
      const proto = this.doc.createElement('span');
      proto.className = 'mc-tag';
      proto.textContent = protocolLabel(p.protocol);
      titleRow.append(dot, title, proto);
      const desc = this.doc.createElement('div');
      desc.className = 'mc-conn-desc';
      const host = this.doc.createElement('span');
      host.className = 'mc-conn-host';
      host.textContent = providerHost(p.base_url);
      desc.append(host, this.doc.createTextNode(' · ' + (p.has_api_key ? '已配置密钥' : '未配置密钥')));
      main.append(titleRow, desc);

      const actions = this.doc.createElement('div');
      actions.className = 'mc-actions-row';
      actions.append(
        this.actionBtn('添加模型', () => {
          void this.openModelPicker(p.name);
        }),
        this.actionBtn('设置', () => this.openProviderForm(p)),
      );
      if (p.source === 'overlay') {
        actions.appendChild(
          this.actionBtn('删除', () => {
            if (this.confirmAction('确定删除连接 ' + p.name + '？')) {
              void this.removeProvider(p.name);
            }
          }),
        );
      }
      row.append(main, actions);
      list.appendChild(row);
    });
  }

  // ---------- Section 2: Model picker & list ----------

  chatgptProviderName() {
    const oauth = this.providerList.find((p) => p.auth_mode === 'chatgpt');
    if (oauth) return oauth.name;
    const fromCatalog = (this.data.providers || []).find((p) => p.auth === 'chatgpt');
    return fromCatalog ? fromCatalog.name : 'chatgpt';
  }

  availableConnections() {
    const out = [];
    const oauthName = this.chatgptProviderName();
    if (this.chatgpt.connected || this.providerList.some((p) => p.auth_mode === 'chatgpt')) {
      out.push({ id: oauthName, label: 'ChatGPT 订阅' });
    }
    const seen = new Set(out.map((c) => c.id));
    for (const p of this.providerList) {
      if (p.auth_mode === 'chatgpt' || seen.has(p.name)) continue;
      seen.add(p.name);
      out.push({ id: p.name, label: p.name });
    }
    for (const p of this.data.providers || []) {
      if (p.auth !== 'chatgpt' && !seen.has(p.name)) {
        seen.add(p.name);
        out.unshift({ id: p.name, label: p.name });
      }
    }
    return out;
  }

  renderConnChips() {
    const box = this.els.connChips;
    if (!box) return;
    box.textContent = '';
    this.availableConnections().forEach((conn) => {
      const chip = this.doc.createElement('button');
      chip.type = 'button';
      chip.className = 'mc-chip' + (conn.id === this.pickerProvider ? ' active' : '');
      chip.textContent = conn.label;
      chip.dataset.provider = conn.id;
      chip.setAttribute('role', 'tab');
      chip.setAttribute('aria-selected', conn.id === this.pickerProvider ? 'true' : 'false');
      chip.onclick = () => {
        void this.selectPickerProvider(conn.id);
      };
      box.appendChild(chip);
    });
  }

  async openModelPicker(provider = '') {
    const conns = this.availableConnections();
    const requested = provider === 'chatgpt' ? this.chatgptProviderName() : provider;
    const preferred = requested || this.pickerProvider ||
      (this.chatgpt.connected ? this.chatgptProviderName() : (conns[0]?.id || ''));
    this.els.pickerPanel.classList.remove('hidden');
    if (this.els.advancedDetails) this.els.advancedDetails.open = false;
    this.els.remoteFilter.value = '';
    await this.selectPickerProvider(preferred);
    this.els.remoteFilter.focus?.();
  }

  closeModelPicker() {
    this.els.pickerPanel.classList.add('hidden');
    this.closeSuggest();
  }

  async selectPickerProvider(provider) {
    this.pickerProvider = provider;
    const providers = (this.data.providers || []).map((p) => p.name);
    if (!providers.includes('chatgpt') && provider === 'chatgpt') providers.push('chatgpt');
    this.fillSelect(this.els.provider, providers, provider);
    this.renderConnChips();
    await this.loadRemote();
  }

  async loadRemote() {
    const prov = this.pickerProvider || this.els.provider.value || '';
    this.setStatus('正在拉取可选模型…');
    try {
      const r = await this.hooks.api(
        '/api/models/remote?provider=' + encodeURIComponent(prov),
      );
      const data = await r.json().catch(() => ({}));
      if (!r.ok || !data.ok) {
        this.setStatus('拉取模型失败: ' + (data.error || String(r.status)), true);
        return;
      }
      this.remoteModels = data.models || [];
      this.remoteDetails = Array.isArray(data.details) && data.details.length
        ? data.details
        : this.remoteModels.map((id) => ({
            id,
            display_name: id,
            context_window: prov === 'chatgpt' ? CHATGPT_CONTEXT_WINDOW : null,
            vision: false,
          }));
      if (this.els.remoteBtn) {
        this.els.remoteBtn.textContent =
          '刷新列表 (' + String(this.remoteModels.length) + ')';
      }
      this.els.remoteSection.classList.remove('hidden');
      this.renderRemoteList();
      if (this.els.advancedDetails?.open) this.openSuggest();
      this.setStatus(
        this.remoteModels.length
          ? '共 ' + String(this.remoteModels.length) + ' 个可选模型，点击即可添加'
          : '该连接暂无可选模型，可展开下方「手动输入模型 ID」添加',
      );
    } catch (err) {
      this.setStatus('拉取模型失败: ' + err.message, true);
    }
  }

  configuredModelMap() {
    const map = new Map();
    (this.data.models || []).forEach((m) => {
      map.set(m.provider + '::' + m.model_id, m.alias);
    });
    return map;
  }

  renderRemoteList() {
    const section = this.els.remoteSection;
    const list = this.els.remoteList;
    if (!list) return;
    list.textContent = '';
    if (!this.remoteModels.length) {
      section.classList.add('hidden');
      return;
    }
    section.classList.remove('hidden');
    const configured = this.configuredModelMap();
    const activeProvider = this.pickerProvider || this.els.provider.value || '';
    const filtered = filterModelDetails(this.remoteDetails, this.els.remoteFilter?.value);
    if (!filtered.length) {
      const empty = this.doc.createElement('div');
      empty.className = 'mc-empty';
      empty.textContent = '没有匹配的模型，可展开下方「手动输入模型 ID」。';
      list.appendChild(empty);
      return;
    }
    filtered.forEach((d) => {
      list.appendChild(this.buildRemoteRow(d, configured.get(activeProvider + '::' + d.id) || ''));
    });
  }

  buildRemoteRow(detail, configuredAlias) {
    const d = typeof detail === 'string'
      ? { id: detail, display_name: detail, context_window: null, vision: false }
      : detail;
    const row = this.doc.createElement('div');
    const isConfigured = Boolean(configuredAlias);
    row.className = 'model-cfg-row model-cfg-remote-row' + (isConfigured ? ' configured' : '');
    const main = this.doc.createElement('div');
    main.className = 'mc-remote-main';
    const title = this.doc.createElement('div');
    title.className = 'mc-remote-title';
    const name = this.doc.createElement('span');
    name.textContent = d.display_name || d.id;
    title.appendChild(name);
    if (d.context_window) {
      const ctx = this.doc.createElement('span');
      ctx.className = 'mc-tag';
      ctx.textContent = formatContextWindow(d.context_window);
      title.appendChild(ctx);
    }
    if (d.vision) {
      const vis = this.doc.createElement('span');
      vis.className = 'mc-tag';
      vis.textContent = '视觉';
      title.appendChild(vis);
    }
    const sub = this.doc.createElement('div');
    sub.className = 'mc-remote-id';
    sub.textContent = d.id;
    main.append(title, sub);
    row.appendChild(main);
    if (isConfigured) {
      const badge = this.doc.createElement('span');
      badge.className = 'model-cfg-badge';
      badge.textContent = '✓ 已添加 · ' + configuredAlias;
      row.appendChild(badge);
      return row;
    }
    const addBtn = this.actionBtn('添加', (e) => {
      e?.stopPropagation?.();
      void this.quickAddRemote(d);
    }, 'btn subtle sm');
    row.appendChild(addBtn);
    row.onclick = () => {
      void this.quickAddRemote(d);
    };
    return row;
  }

  async quickAddRemote(detail) {
    const alias = suggestAlias(detail.id, this.existingAliases());
    const provider = this.pickerProvider || this.els.provider.value || this.chatgptProviderName();
    const isChatgpt = provider === this.chatgptProviderName();
    const contextWindow = Number(detail.context_window) ||
      (isChatgpt ? CHATGPT_CONTEXT_WINDOW : DEFAULT_CONTEXT_WINDOW);
    const r = await this.hooks.api('/api/models/' + encodeURIComponent(alias), {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        model_id: detail.id,
        provider,
        vision: Boolean(detail.vision),
        fallback: '',
        context_window: contextWindow,
      }),
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok || !data.ok) {
      this.setStatus('添加模型失败: ' + (data.error || String(r.status)), true);
      return;
    }
    this.hooks.notify?.('已添加模型 ' + alias + ' (' + detail.id + ')');
    this.hooks.onChanged?.(alias);
    this.applyCatalog(data);
    this.setStatus('已添加 ' + alias + '，可继续挑选或点击「测试」验证连通性');
  }

  filteredConfiguredModels() {
    const q = String(this.els.modelFilter?.value || '').trim().toLowerCase();
    const models = this.data.models || [];
    if (!q) return models;
    return models.filter((m) =>
      String(m.alias || '').toLowerCase().includes(q) ||
      String(m.model_id || '').toLowerCase().includes(q) ||
      String(m.provider || '').toLowerCase().includes(q),
    );
  }

  renderList() {
    const list = this.els.list;
    if (!list) return;
    list.textContent = '';
    const total = (this.data.models || []).length;
    if (this.els.modelCount) this.els.modelCount.textContent = String(total);
    const models = this.filteredConfiguredModels();
    if (!models.length) {
      const empty = this.doc.createElement('div');
      empty.className = 'mc-empty';
      empty.textContent = total
        ? '没有匹配的模型'
        : '还没有添加模型。点击「+ 添加模型」，从已连接的账号中一键挑选。';
      list.appendChild(empty);
      return;
    }
    models.forEach((m) => {
      list.appendChild(this.buildRow(m));
    });
  }

  buildRow(m) {
    const row = this.doc.createElement('div');
    row.className = 'model-cfg-row mc-model-row';
    row.dataset.alias = m.alias;
    const isDef = m.alias === this.data.default;
    const isChatgpt = m.provider === 'chatgpt';

    const main = this.doc.createElement('div');
    main.className = 'mc-model-main';
    const title = this.doc.createElement('div');
    title.className = 'mc-model-title';
    const aliasEl = this.doc.createElement('span');
    aliasEl.className = 'mc-model-alias';
    aliasEl.textContent = m.alias;
    title.appendChild(aliasEl);
    if (isDef) {
      const defTag = this.doc.createElement('span');
      defTag.className = 'mc-badge ok';
      defTag.textContent = '默认';
      title.appendChild(defTag);
    }
    const srcTag = this.doc.createElement('span');
    srcTag.className = 'mc-badge' + (isChatgpt ? ' plan' : '');
    srcTag.textContent = isChatgpt ? 'ChatGPT 套餐' : (m.provider || 'API');
    title.appendChild(srcTag);

    const sub = this.doc.createElement('div');
    sub.className = 'mc-model-sub';
    const idEl = this.doc.createElement('span');
    idEl.className = 'mc-model-id';
    idEl.textContent = m.model_id;
    sub.appendChild(idEl);
    const ctxTag = this.doc.createElement('span');
    ctxTag.className = 'mc-tag';
    ctxTag.textContent = formatContextWindow(m.context_window) + ' 上下文';
    sub.appendChild(ctxTag);
    if (m.vision) {
      const vis = this.doc.createElement('span');
      vis.className = 'mc-tag';
      vis.textContent = '视觉';
      sub.appendChild(vis);
    }
    if (m.fallback) {
      const fb = this.doc.createElement('span');
      fb.className = 'mc-tag';
      fb.textContent = '降级 → ' + m.fallback;
      sub.appendChild(fb);
    }
    const inRate = formatPrice(m.input_cost_per_1m);
    const outRate = formatPrice(m.output_cost_per_1m);
    const cachedRate =
      m.cached_input_cost_per_1m !== undefined &&
      m.cached_input_cost_per_1m !== null &&
      Number(m.cached_input_cost_per_1m) > 0
        ? '缓存 ' + formatPrice(m.cached_input_cost_per_1m) + '/1M'
        : '';
    const priced = m.priced !== false && (inRate || outRate);
    const priceTag = this.doc.createElement('span');
    priceTag.className = 'mc-tag' + (priced ? '' : ' muted');
    priceTag.textContent = priced
      ? `入${inRate || '$0'}/出${outRate || '$0'}每1M` + (cachedRate ? ' · ' + cachedRate : '')
      : '未定价';
    sub.appendChild(priceTag);
    main.append(title, sub);

    const side = this.doc.createElement('div');
    side.className = 'mc-model-side';
    const actions = this.doc.createElement('div');
    actions.className = 'model-cfg-actions';
    const testState = this._testStates.get(m.alias) || {};
    const testLabel = testState.loading ? '测试中…' : '测试';
    const testBtn = this.actionBtn(testLabel, () => {
      void this.testModel(m.alias);
    });
    testBtn.disabled = Boolean(testState.loading);
    const defBtn = this.actionBtn(isDef ? '✓ 默认' : '设为默认', () => {
      void this.setDefault(m.alias);
    });
    defBtn.disabled = isDef;
    actions.append(
      testBtn,
      defBtn,
      this.actionBtn('编辑', () => this.edit(m)),
      this.actionBtn('删除', () => {
        if (this.confirmAction('确定删除模型 ' + m.alias + '？')) {
          void this.remove(m.alias);
        }
      }),
    );
    side.appendChild(actions);
    if (testState.loading || testState.text) {
      const res = this.doc.createElement('div');
      res.className = 'mc-test-result' + (testState.ok === true ? ' ok' : testState.ok === false ? ' err' : '');
      if (testState.loading) {
        const spin = this.doc.createElement('span');
        spin.className = 'mc-spin';
        res.append(spin, this.doc.createTextNode(' 正在连接…'));
      } else {
        res.textContent = testState.text;
        if (testState.error) res.title = testState.error;
      }
      side.appendChild(res);
    }
    row.append(main, side);
    return row;
  }

  actionBtn(label, run, className = 'ghost-btn sm') {
    const btn = this.doc.createElement('button');
    btn.type = 'button';
    btn.className = className;
    btn.textContent = label;
    btn.onclick = run;
    return btn;
  }

  async testModel(alias) {
    this._testStates.set(alias, { loading: true });
    this.renderList();
    try {
      const r = await this.hooks.api('/api/models/test', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ alias }),
      });
      const data = await r.json().catch(() => ({}));
      if (r.ok && data.ok) {
        const secs = (Number(data.latency_ms || 0) / 1000).toFixed(1);
        this._testStates.set(alias, { ok: true, text: '✓ ' + secs + 's' });
      } else {
        const err = String(data.error || '连接失败 (' + String(r.status) + ')');
        this._testStates.set(alias, {
          ok: false,
          text: '✗ ' + (err.length > 40 ? err.slice(0, 40) + '…' : err),
          error: err,
        });
      }
    } catch (err) {
      this._testStates.set(alias, { ok: false, text: '✗ 网络错误', error: err.message });
    }
    this.renderList();
  }

  edit(m) {
    this._aliasTouched = true;
    this.els.pickerPanel.classList.remove('hidden');
    if (this.els.advancedDetails) this.els.advancedDetails.open = true;
    this.els.alias.value = m.alias;
    this.els.modelId.value = m.model_id;
    const providers = (this.data.providers || []).map((p) => p.name);
    if (m.provider && !providers.includes(m.provider)) providers.push(m.provider);
    this.fillSelect(this.els.provider, providers, m.provider);
    this.els.vision.checked = Boolean(m.vision);
    if (this.els.contextWindow) {
      this.els.contextWindow.value = String(m.context_window || DEFAULT_CONTEXT_WINDOW);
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
    this.els.modelId.focus?.();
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
      this.setStatus('上下文窗口需为不小于 1024 的整数', true);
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
    this.applyCatalog(data);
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
    this.applyCatalog(data);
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
    this.applyCatalog(data);
  }

  // ---------- Section 3: Routing & Dreaming ----------

  usableModelOptions() {
    return (this.data.models || [])
      .filter((m) => m.usable !== false)
      .map((m) => ({ value: m.alias, label: m.alias + ' · ' + m.model_id }));
  }

  renderDefaultSelect() {
    const sel = this.els.defaultModelSelect;
    if (!sel) return;
    const options = (this.data.models || []).map((m) => ({
      value: m.alias,
      label: m.alias + ' · ' + m.model_id,
    }));
    this.fillSelect(sel, options, this.data.default || '', options.length ? '' : '暂无模型');
  }

  renderRoutes() {
    const grid = this.els.routesGrid;
    if (!grid) return;
    grid.textContent = '';
    const routes = this.routes.filter((r) => r.specialist !== 'dreaming');
    if (!routes.length) {
      const empty = this.doc.createElement('div');
      empty.className = 'muted';
      empty.textContent = '各分身默认跟随上方「默认模型」。';
      grid.appendChild(empty);
      return;
    }
    const defAlias = this.data.default || 'default';
    const options = this.usableModelOptions();
    routes.forEach((r) => {
      const label = this.doc.createElement('label');
      label.className = 'field-label';
      const head = this.doc.createElement('span');
      head.textContent = specialistLabel(r.specialist) + ' ';
      const hint = this.doc.createElement('span');
      hint.className = 'mc-route-hint';
      hint.textContent = '当前: ' + (r.effective_alias || defAlias);
      head.appendChild(hint);
      const sel = this.doc.createElement('select');
      sel.className = 'text-input';
      sel.dataset.specialist = r.specialist;
      sel.setAttribute('aria-label', specialistLabel(r.specialist) + '模型');
      this.fillSelect(
        sel,
        options,
        r.alias || '',
        '跟随默认 (' + defAlias + ')',
      );
      sel.addEventListener('change', () => {
        void this.setSpecialistRoute(r.specialist, sel.value);
      });
      label.append(head, sel);
      grid.appendChild(label);
    });
  }

  async setSpecialistRoute(specialist, alias) {
    const r = await this.hooks.api('/api/models/routes', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ specialist, alias: alias || 'default' }),
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok || !data.ok) {
      this.setStatus('保存分身模型失败: ' + (data.error || String(r.status)), true);
      return;
    }
    if (Array.isArray(data.routes)) {
      this.routes = data.routes;
      this.renderRoutes();
      this.renderDreamingFromRoute();
    }
    this.hooks.notify?.('已更新 ' + specialist + ' 模型 → ' + (alias || '跟随默认'));
    this.hooks.onChanged?.(alias);
    this.setStatus('已保存 ' + specialistLabel(specialist) + ' 的模型分工');
  }

  renderDreamingFromRoute() {
    const sel = this.els.dreamingSelect;
    const route = (this.routes || []).find((r) => r.specialist === 'dreaming');
    if (!sel || !route) return false;
    const defaultAlias = String(this.data.default || 'default');
    const configured = String(route.configured_alias || 'default');
    const effective = String(route.effective_alias || defaultAlias);
    const modelId = String(route.model_id || '');
    const options = [
      { value: 'default', label: '跟随默认模型 (' + defaultAlias + ')' },
    ];
    (this.data.models || []).forEach((item) => {
      if (!item || !item.alias || item.alias === 'default') return;
      options.push({
        value: item.alias,
        label: item.alias + (item.model_id ? ' · ' + item.model_id : ''),
      });
    });
    if (configured !== 'default' && !options.some((o) => o.value === configured)) {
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
      const suffix = modelId && modelId !== effective ? ' (' + modelId + ')' : '';
      this.els.dreamingCurrent.textContent = '当前生效：' + effective + suffix;
    }
    return true;
  }

  async refreshDreamingModel() {
    const sel = this.els.dreamingSelect;
    if (!sel) return;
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
    const effective = String(info?.alias || this.data.current?.model || defaultAlias);
    const modelId = String(info?.model_id || '');
    const catalogModels = Array.isArray(this.data.models) ? this.data.models : [];
    const available = Array.isArray(info?.available) && info.available.length
      ? info.available
      : catalogModels.filter((m) => m && m.configured !== false);
    const options = [
      { value: 'default', label: '跟随默认模型 (' + defaultAlias + ')' },
    ];
    available.forEach((item) => {
      if (!item || !item.alias || item.alias === 'default') return;
      const mid = item.model_id ? ' · ' + item.model_id : '';
      options.push({ value: item.alias, label: item.alias + mid });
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
      const suffix = modelId && modelId !== effective ? ' (' + modelId + ')' : '';
      this.els.dreamingCurrent.textContent = '当前生效：' + effective + suffix;
    }
  }

  async saveDreamingModel() {
    const alias = String(this.els.dreamingSelect?.value || '').trim() || 'default';
    if ((this.routes || []).some((r) => r.specialist === 'dreaming')) {
      this.els.dreamingSaveBtn?.classList.add('hidden');
      this.hooks.notify?.('已保存记忆整理模型');
      await this.setSpecialistRoute('dreaming', alias === 'default' ? '' : alias);
      return;
    }
    try {
      const r = await this.hooks.api('/api/models/dreaming', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ alias }),
      });
      const data = await r.json().catch(() => ({}));
      if (!r.ok || !data.ok) {
        this.setStatus('保存记忆模型失败: ' + (data.error || String(r.status)), true);
        return;
      }
      this.els.dreamingSaveBtn?.classList.add('hidden');
      this.hooks.notify?.('已保存记忆整理模型');
      await this.refreshDreamingModel();
    } catch (err) {
      this.setStatus('保存记忆模型失败: ' + err.message, true);
    }
  }
}
