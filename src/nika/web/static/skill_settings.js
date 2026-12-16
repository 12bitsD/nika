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
    this.roles = [];
    Object.entries(SKILL_IDS).forEach(([key, id]) => {
      this.els[key] = els[key] || doc.getElementById(id);
    });
    if (this.els.refreshBtn) {
      this.els.refreshBtn.onclick = () => {
        void this.load();
      };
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

  async toggle(name, role, enabled, input) {
    if (this._locked) {
      return;
    }
    const startLoadSeq = this._loadSeq;
    const key = this._cellKey(name, role);
    const seq = (this._cellSeq.get(key) || 0) + 1;
    this._cellSeq.set(key, seq);
    this._busySeq.set(key, seq);
    const target = input || this._findInput(name, role);
    const hadFocus = Boolean(target && this.doc.activeElement === target);
    if (hadFocus) {
      this._focusCell = { skill: name, role };
    }
    if (target) {
      target.disabled = true;
    }
    let r = null;
    let epoch = 0;
    try {
      const send = () => this._sendToggle(name, role, enabled);
      const queued = this._toggleChain.then(send, send);
      this._toggleChain = queued.then(
        () => undefined,
        () => undefined,
      );
      ({ r, epoch } = await queued);
    } finally {
      if (this._busySeq.get(key) === seq) {
        this._busySeq.delete(key);
      }
    }
    if (seq !== this._cellSeq.get(key)) {
      return;
    }
    const data = r ? await r.json().catch(() => ({})) : {};
    if (!r || !r.ok || !data.ok) {
      const reason = data.error || String(r?.status || '网络错误');
      const loadSeq = await this.load({ keepStatus: true });
      if (loadSeq === this._loadSeq) {
        this.setStatus('切换失败: ' + reason, true);
      }
      return;
    }
    this._appliedToggleEpoch = Math.max(this._appliedToggleEpoch, epoch);
    const liveInput =
      target && target.parentNode ? target : this._findInput(name, role);
    if (this._loadSeq > startLoadSeq) {
      await this.load({ keepStatus: true });
    } else if (liveInput && !data.registry_error) {
      this._applySnapshotInPlace(data);
      const active = this.doc.activeElement;
      if (
        hadFocus &&
        !liveInput.disabled &&
        (!active || active === this.doc.body)
      ) {
        liveInput.focus?.();
      }
    } else {
      this.render(data);
    }
    if (seq === this._cellSeq.get(key)) {
      this.setStatus('已更新，下一轮对话生效。');
    }
    this.hooks.onChanged?.();
  }

  _applySnapshotInPlace(data) {
    this._locked = Boolean(data.registry_error);
    const byName = new Map((data.skills || []).map((s) => [s.name, s]));
    walkInputs(this.els.list, (input) => {
      const role = input.dataset.role || '';
      const key = this._cellKey(input.dataset.skill, role);
      if (this._busySeq.has(key)) {
        return;
      }
      const skill = byName.get(input.dataset.skill);
      if (!skill) {
        return;
      }
      const checked = (skill.enabled_roles || []).includes(role);
      const missing = (skill.missing_tools_by_role || {})[role] || [];
      const invalid = skill.status !== 'ok';
      input.checked = checked;
      input.disabled =
        Boolean(this._locked) || (!checked && (invalid || missing.length > 0));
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
    input.disabled =
      Boolean(this._locked) || (!checked && (invalid || missing.length > 0));
    input.dataset.skill = skill.name;
    input.dataset.role = role;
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
    const focusCell =
      active && active.tagName === 'INPUT' && active.dataset?.skill
        ? { skill: active.dataset.skill, role: active.dataset.role || '' }
        : !active || active === this.doc.body
          ? this._focusCell
          : null;
    box.textContent = '';
    this._locked = Boolean(data.registry_error);
    this.roles = data.roles || [];
    const skills = data.skills || [];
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
      walkInputs(box, (input) => {
        if (
          input.dataset.skill === focusCell.skill &&
          input.dataset.role === focusCell.role &&
          !input.disabled
        ) {
          input.focus?.();
        }
      });
    }
  }

  async load({ keepStatus = false } = {}) {
    const seq = ++this._loadSeq;
    if (!keepStatus) {
      this.setStatus('正在加载技能目录…');
    }
    const epochAtStart = this._toggleEpoch;
    const r = await this.hooks.api('/api/skills').catch(() => null);
    if (seq !== this._loadSeq) {
      return seq;
    }
    if (this._appliedToggleEpoch > epochAtStart) {
      return this.load({ keepStatus: true });
    }
    const data = r ? await r.json().catch(() => ({})) : {};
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
