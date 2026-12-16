const SKILL_IDS = {
  panel: 'skillsCfgPanel',
  list: 'skillsCfgList',
  status: 'skillsCfgStatus',
  refreshBtn: 'skillsCfgRefreshBtn',
};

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

function walkInputs(root, visit) {
  if (!root) {
    return;
  }
  if (root.tagName === 'INPUT' && root.dataset?.skill) {
    visit(root);
  }
  for (const child of root.children || []) {
    walkInputs(child, visit);
  }
}

export class SkillSettingsController {
  constructor(doc, els = {}, hooks = {}) {
    this.doc = doc;
    this.hooks = hooks;
    this.els = {};
    this._loadSeq = 0;
    this._cellSeq = new Map();
    this._busySeq = new Map();
    this._toggleChain = Promise.resolve();
    this._toggleEpoch = 0;
    this._appliedToggleEpoch = 0;
    this._locked = false;
    this._focusCell = null;
    this._skillsByName = new Map();
    this._confirmedSkills = new Map();
    this.roles = [];
    Object.entries(SKILL_IDS).forEach(([key, id]) => {
      this.els[key] = els[key] || doc.getElementById(id);
    });
    if (this.els.refreshBtn) {
      this.els.refreshBtn.onclick = () => {
        void this.load();
      };
    }
    const clearNonCheckboxFocus = (e) => {
      if (e.target?.tagName !== 'INPUT') {
        this._focusCell = null;
      }
    };
    const focusRoots = new Set(
      [this.els.panel, doc.getElementById?.('modelCfgOverlay')].filter(Boolean),
    );
    for (const root of focusRoots) {
      root.addEventListener?.('mousedown', clearNonCheckboxFocus);
      root.addEventListener?.('focusin', clearNonCheckboxFocus);
    }
  }

  setStatus(msg, isError = false) {
    if (!this.els.status) {
      return;
    }
    this.els.status.textContent = msg;
    this.els.status.classList.toggle('err-text', isError);
  }

  _cellKey(name, role) {
    return name + '\n' + role;
  }

  _sendToggle(name, role, enabled) {
    const epoch = ++this._toggleEpoch;
    return this.hooks
      .api('/api/skills/toggle', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, role, enabled }),
      })
      .catch(() => null)
      .then((r) => ({ r, epoch }));
  }

  _findInput(name, role) {
    let found = null;
    walkInputs(this.els.list, (el) => {
      if (el.dataset.skill === name && el.dataset.role === role) {
        found = el;
      }
    });
    return found;
  }

  _isConnected(el) {
    if (!el) {
      return false;
    }
    if (typeof el.isConnected === 'boolean') {
      return el.isConnected;
    }
    let cur = el;
    while (cur) {
      if (cur === this.doc.body || cur === this.doc.documentElement) {
        return true;
      }
      cur = cur.parentNode;
    }
    return false;
  }

  _modalOpen() {
    const overlay = this.doc.getElementById?.('modelCfgOverlay');
    return !overlay || !overlay.classList.contains('hidden');
  }

  _isCellBlocked(skillName, role, checked) {
    const skill = this._skillsByName.get(skillName);
    const missing = (skill?.missing_tools_by_role || {})[role] || [];
    const invalid = skill ? skill.status !== 'ok' : false;
    return Boolean(this._locked) || (!checked && (invalid || missing.length > 0));
  }

  _restoreCellFocus(skillName, role) {
    const active = this.doc.activeElement;
    if (
      !this._modalOpen() ||
      !this._focusCell ||
      this._focusCell.skill !== skillName ||
      this._focusCell.role !== role ||
      (active && active !== this.doc.body)
    ) {
      return;
    }
    const input = this._findInput(skillName, role);
    if (input && !input.disabled && this._isConnected(input)) {
      input.focus?.();
    }
  }

  async toggle(name, role, enabled, input) {
    if (this._locked) {
      return;
    }
    const key = this._cellKey(name, role);
    const seq = (this._cellSeq.get(key) || 0) + 1;
    this._cellSeq.set(key, seq);
    this._busySeq.set(key, seq);
    const target = input || this._findInput(name, role);
    if (target && this.doc.activeElement === target) {
      this._focusCell = { skill: name, role };
    }
    if (target) {
      target.disabled = true;
    }
    const run = async () => {
      const { r, epoch } = await this._sendToggle(name, role, enabled);
      const data = r ? await r.json().catch(() => ({})) : {};
      const succeeded = Boolean(r && r.ok && data.ok);
      if (seq !== this._cellSeq.get(key)) {
        if (succeeded && epoch >= this._appliedToggleEpoch) {
          this._appliedToggleEpoch = epoch;
          this._recordConfirmed(data);
        }
        return;
      }
      if (this._busySeq.get(key) === seq) {
        this._busySeq.delete(key);
      }
      const liveInput =
        target && this._isConnected(target) ? target : this._findInput(name, role);
      if (succeeded && epoch < this._appliedToggleEpoch) {
        // Never let an older snapshot overwrite newer state for other cells.
        const confirmed = this._confirmedSkills.get(name);
        if (confirmed && liveInput && this._isConnected(liveInput)) {
          const checked = (confirmed.enabled_roles || []).includes(role);
          liveInput.checked = checked;
          liveInput.disabled =
            this._busySeq.has(key) || this._isCellBlocked(name, role, checked);
        }
        return;
      }
      if (succeeded) {
        this._appliedToggleEpoch = epoch;
        this._recordConfirmed(data);
      }
      if (!succeeded) {
        const reason = data.error || String(r?.status || '网络错误');
        const confirmed = this._confirmedSkills.get(name);
        const rollback = confirmed
          ? (confirmed.enabled_roles || []).includes(role)
          : !enabled;
        if (liveInput && this._isConnected(liveInput)) {
          liveInput.checked = rollback;
          liveInput.disabled =
            this._busySeq.has(key) || this._isCellBlocked(name, role, rollback);
        }
        this._restoreCellFocus(name, role);
        this.setStatus('切换失败: ' + reason, true);
        void this.load({ keepStatus: true });
        return;
      }
      if (data.registry_error || !liveInput) {
        this.render(data);
      } else {
        this._applySnapshotInPlace(data);
      }
      this._restoreCellFocus(name, role);
      this.setStatus('已更新，下一轮对话生效。');
      this.hooks.onChanged?.();
    };
    // Serialize request + body parse + snapshot application as one critical
    // section so snapshots are applied in the exact order the server committed.
    const queued = this._toggleChain.then(run, run);
    this._toggleChain = queued.then(
      () => undefined,
      () => undefined,
    );
    await queued;
  }

  _recordConfirmed(data) {
    for (const skill of data.skills || []) {
      this._confirmedSkills.set(skill.name, skill);
    }
  }

  _applySnapshotInPlace(data) {
    this._locked = Boolean(data.registry_error);
    this._recordConfirmed(data);
    const byName = new Map((data.skills || []).map((s) => [s.name, s]));
    walkInputs(this.els.list, (input) => {
      const skillName = input.dataset.skill;
      const role = input.dataset.role || '';
      const key = this._cellKey(skillName, role);
      if (this._busySeq.has(key)) {
        input.disabled = true;
        return;
      }
      const skill = byName.get(skillName);
      if (!skill) {
        return;
      }
      this._skillsByName.set(skillName, skill);
      input.checked = (skill.enabled_roles || []).includes(role);
      input.disabled = this._isCellBlocked(skillName, role, input.checked);
    });
  }

  renderRoleCheckbox(skill, role) {
    const missing = (skill.missing_tools_by_role || {})[role] || [];
    const invalid = skill.status !== 'ok';
    const checked = (skill.enabled_roles || []).includes(role);
    const label = makeEl(this.doc, 'label', 'skill-cfg-check');
    const input = this.doc.createElement('input');
    input.type = 'checkbox';
    input.checked = checked;
    input.dataset.skill = skill.name;
    input.dataset.role = role;
    input.disabled =
      this._busySeq.has(this._cellKey(skill.name, role)) ||
      this._isCellBlocked(skill.name, role, checked);
    let tip = invalid
      ? '技能无效: ' + (skill.error || 'SKILL.md 解析失败')
      : '';
    if (!invalid && missing.length > 0) {
      tip =
        role +
        ' 缺少必需工具: ' +
        missing.join(', ') +
        '（请先用 tool_manage 开通）';
    }
    if (tip) {
      label.title = tip;
      input.title = tip;
    }
    input.onfocus = () => {
      this._focusCell = { skill: skill.name, role };
    };
    input.onchange = () => {
      void this.toggle(skill.name, role, Boolean(input.checked), input);
    };
    label.appendChild(input);
    label.appendChild(makeEl(this.doc, 'span', '', ' ' + role));
    return label;
  }

  renderSkill(skill) {
    const ok = skill.status === 'ok';
    const row = makeEl(this.doc, 'div', 'skill-cfg-card' + (ok ? ' ok' : ' fail'));
    const origin = skill.origin || 'builtin';
    const head = makeEl(
      this.doc,
      'div',
      'skill-cfg-head',
      (ok ? '' : '! ') + skill.name + ' · ' + origin,
    );
    row.appendChild(head);
    if (skill.description) {
      row.appendChild(makeEl(this.doc, 'div', 'skill-cfg-hint', skill.description));
    }
    if (skill.error) {
      row.appendChild(makeEl(this.doc, 'div', 'skill-cfg-error err-text', skill.error));
    }
    if (skill.shadow_error) {
      row.appendChild(
        makeEl(this.doc, 'div', 'skill-cfg-hint', '⚠ ' + skill.shadow_error),
      );
    }
    if (skill.warning) {
      row.appendChild(makeEl(this.doc, 'div', 'skill-cfg-hint', '⚠ ' + skill.warning));
    }
    if (this.roles.length) {
      const roles = makeEl(this.doc, 'div', 'skill-cfg-roles');
      roles.setAttribute('role', 'group');
      roles.setAttribute('aria-label', skill.name + ' 启用角色');
      this.roles.forEach((role) => {
        roles.appendChild(this.renderRoleCheckbox(skill, role));
      });
      row.appendChild(roles);
    }
    return row;
  }

  render(data) {
    const box = this.els.list;
    const active = this.doc.activeElement;
    if (active && active.tagName === 'INPUT' && active.dataset?.skill) {
      this._focusCell = {
        skill: active.dataset.skill,
        role: active.dataset.role || '',
      };
    } else if (active && active !== this.doc.body) {
      this._focusCell = null;
    }
    const focusCell = this._focusCell;
    box.textContent = '';
    this._locked = Boolean(data.registry_error);
    this.roles = data.roles || [];
    const skills = data.skills || [];
    this._skillsByName = new Map(skills.map((s) => [s.name, s]));
    this._recordConfirmed(data);
    if (data.registry_error) {
      box.appendChild(
        makeEl(
          this.doc,
          'div',
          'skill-cfg-card fail',
          'skills.toml 配置异常（修改已锁定，请先修复文件）: ' + data.registry_error,
        ),
      );
    }
    if (data.scan_error) {
      box.appendChild(
        makeEl(
          this.doc,
          'div',
          'skill-cfg-card fail',
          '技能目录读取警告: ' + data.scan_error,
        ),
      );
    }
    if (!skills.length) {
      if (!data.registry_error) {
        box.appendChild(makeEl(this.doc, 'div', 'muted', '暂无技能'));
      }
      return;
    }
    skills.forEach((skill) => {
      box.appendChild(this.renderSkill(skill));
    });
    if (focusCell) {
      this._restoreCellFocus(focusCell.skill, focusCell.role);
    }
  }

  async load({ keepStatus = false } = {}) {
    const seq = ++this._loadSeq;
    if (!keepStatus) {
      this.setStatus('正在加载技能目录…');
    }
    const appliedAtStart = this._appliedToggleEpoch;
    const r = await this.hooks.api('/api/skills').catch(() => null);
    if (seq !== this._loadSeq) {
      return seq;
    }
    const data = r ? await r.json().catch(() => ({})) : {};
    if (seq !== this._loadSeq) {
      return seq;
    }
    if (this._appliedToggleEpoch > appliedAtStart) {
      return this.load({ keepStatus: true });
    }
    if (!r || !r.ok || !data.ok) {
      const reason = data.error || String(r?.status || '网络错误');
      this.setStatus('加载失败: ' + reason, true);
      return seq;
    }
    this.render(data);
    if (!keepStatus) {
      this.setStatus('勾选后下一轮对话生效；安装新技能请让 main 使用 skill_manage。');
    }
    return seq;
  }
}
