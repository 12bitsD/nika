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

export class SkillSettingsController {
  constructor(doc, els = {}, hooks = {}) {
    this.doc = doc;
    this.hooks = hooks;
    this.els = {};
    this._seq = 0;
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

  async toggle(name, role, enabled, input) {
    const seq = ++this._seq;
    if (input) {
      input.disabled = true;
    }
    const r = await this.hooks
      .api('/api/skills/toggle', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, role, enabled }),
      })
      .catch(() => null);
    if (seq !== this._seq) {
      return;
    }
    const data = r ? await r.json().catch(() => ({})) : {};
    if (!r || !r.ok || !data.ok) {
      const reason = data.error || String(r?.status || '网络错误');
      const loadSeq = await this.load({ keepStatus: true });
      if (loadSeq === this._seq) {
        this.setStatus('切换失败: ' + reason, true);
      }
      return;
    }
    this.render(data);
    this.setStatus('已更新，下一轮对话生效。');
    this.hooks.onChanged?.();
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
    input.setAttribute('aria-label', skill.name + ' · ' + role);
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
    const roles = makeEl(this.doc, 'div', 'skill-cfg-roles');
    roles.setAttribute('role', 'group');
    roles.setAttribute('aria-label', skill.name + ' 启用角色');
    (this.roles || []).forEach((role) => {
      roles.appendChild(this.renderRoleCheckbox(skill, role));
    });
    row.appendChild(roles);
    return row;
  }

  render(data) {
    const box = this.els.list;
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
      box.appendChild(makeEl(this.doc, 'div', 'muted', '暂无技能'));
      return;
    }
    skills.forEach((skill) => {
      box.appendChild(this.renderSkill(skill));
    });
  }

  async load({ keepStatus = false } = {}) {
    const seq = ++this._seq;
    if (!keepStatus) {
      this.setStatus('正在加载技能目录…');
    }
    const r = await this.hooks.api('/api/skills').catch(() => null);
    if (seq !== this._seq) {
      return seq;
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
