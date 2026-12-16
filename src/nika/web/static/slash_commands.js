import { RESERVED_SLASH_NAMES, SKILL_NAME_RE } from './slash_skills.js';
import { AGENTS, THEMES } from './store.js';

function isPathLike(name) {
  return (
    name === '/' ||
    name.includes('/', 1) ||
    /^\/[^/\s]+\.[A-Za-z0-9]+$/.test(name)
  );
}

export class SlashCommandRouter {
  constructor(composer, hooks) {
    this.composer = composer;
    this.hooks = hooks;
  }

  execute(raw, { canPrefill = true } = {}) {
    const text = raw.trim();
    if (!text.startsWith('/')) {
      return false;
    }
    const [name, ...rest] = text.split(/\s+/);
    const arg = rest.join(' ').trim();
    if (name.toLowerCase() === '/btw') {
      if (arg) {
        if (!this.hooks.onBtw) {
          this.hooks.notify('/btw 暂不可用');
          return 'handled';
        }
        return Promise.resolve(this.hooks.onBtw(arg));
      }
      if (canPrefill) {
        this.composer?.setInputValue?.('/btw ');
        this.composer?.focus?.();
      }
      this.hooks.notify('用法: /btw <问题>（只读旁路快问，不打断当前主任务）');
      return 'prefill';
    }
    if (name.toLowerCase() === '/wish') {
      if (arg) {
        return false;
      }
      if (canPrefill) {
        this.composer?.setInputValue?.('/wish ');
        this.composer?.focus?.();
      }
      this.hooks.notify('用法: /wish <愿望或目标文件>');
      return 'prefill';
    }
    if (name.toLowerCase() === '/prove') {
      if (arg) {
        return false;
      }
      if (canPrefill) {
        this.composer?.setInputValue?.('/prove ');
        this.composer?.focus?.();
      }
      this.hooks.notify('用法: /prove <任务>（按分级形式化验证节拍执行）');
      return 'prefill';
    }
    if (name.toLowerCase() === '/rewind') {
      return false;
    }
    const handlers = {
      '/plan': () => this.hooks.togglePlanMode?.(),
      '/dashboard': () => this.hooks.openDashboard?.(),
      '/theme': () => this.theme(arg),
      '/agent': () => this.agent(arg),
      '/ws': () => this.workspace(arg),
      '/model': () => this.model(arg),
      '/compact': () => this.hooks.compactContext?.(),
    };
    if (handlers[name]) {
      handlers[name]();
      return 'handled';
    }
    const found = this.hooks.slashCommands().find((c) => {
      return c.cmd === name;
    });
    if (found) {
      found.run();
      return 'handled';
    }
    const skillName = name.slice(1);
    if (
      SKILL_NAME_RE.test(skillName) &&
      !RESERVED_SLASH_NAMES.has(skillName) &&
      (this.hooks.slashSkillsUnavailable?.() ||
        this.hooks.slashSkills?.()?.some((s) => s.name === skillName))
    ) {
      return false;
    }
    if (isPathLike(name)) {
      return false;
    }
    this.hooks.notify('unknown command: ' + name + ' (try /help)');
    return 'unknown';
  }

  theme(arg) {
    if (THEMES.some((t) => t.id === arg)) {
      this.hooks.applyTheme(arg);
      this.hooks.notify('theme → ' + arg);
      return;
    }
    this.hooks.openPalette('theme');
  }

  agent(arg) {
    if (AGENTS.includes(arg)) {
      this.composer.setSpecialist(arg);
      this.hooks.switchAgent?.(arg);
      this.hooks.notify('agent → ' + arg);
      return;
    }
    this.hooks.openPalette('agent');
  }

  model(arg) {
    if (arg && this.hooks.switchModel) {
      this.hooks.switchModel(arg);
      return;
    }
    this.hooks.openPalette('model');
  }

  workspace(arg) {
    if (!arg) {
      if (this.hooks.openPalette) {
        this.hooks.openPalette('workspace');
      } else {
        this.composer?.focusWorkspace?.(this.hooks.isMobile());
      }
      return;
    }
    if (!this.hooks.tryBindWorkspace) {
      this.hooks.openPalette?.('workspace', { query: arg });
      return;
    }
    Promise.resolve(this.hooks.tryBindWorkspace(arg))
      .then((res) => {
        if (res?.ok) {
          this.hooks.notify(
            res.followed ? 'ws → 自动跟随' : 'ws → ' + (res.workspace || arg),
          );
        } else {
          this.hooks.openPalette?.('workspace', { query: arg });
        }
      })
      .catch(() => {
        this.hooks.openPalette?.('workspace', { query: arg });
      });
  }
}
