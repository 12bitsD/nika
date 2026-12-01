import { STARTERS, sourceLabel } from './store.js';

export function buildSlashDefinitions(actions) {
  return [
    { cmd: '/new', desc: '新建 Web 会话', run: actions.newSession },
    {
      cmd: '/sessions',
      desc: '浏览并切换会话',
      run: actions.openSessions,
    },
    {
      cmd: '/theme ',
      desc: '切换主题 (/theme amber)',
      run: () => actions.openPalette('theme'),
    },
    {
      cmd: '/agent ',
      desc: '指定分身 (/agent coder)',
      run: () => actions.openPalette('agent'),
    },
    {
      cmd: '/ws ',
      desc: '设置目标仓库 (/ws nika-bot)',
      run: actions.focusWorkspace,
    },
    {
      cmd: '/archive',
      desc: '归档当前会话',
      run: actions.archiveCurrent,
    },
    { cmd: '/stop', desc: '停止当前运行任务', run: actions.stopCurrent },
    { cmd: '/help', desc: '查看可用命令', run: actions.showHelp },
  ];
}

export function buildRootCommands(getContext, actions) {
  const ctx = getContext();
  const archLabel = (ctx.showArchived ? '[x] ' : '[ ] ') + '显示已归档会话';
  return [
    {
      section: 'commands',
      label: '[+ new] 新建 Web 会话',
      hint: '/new',
      run: actions.newSession,
    },
    {
      label: '[sessions] 浏览全部会话',
      hint: '/sessions',
      run: () => actions.openPalette('sessions'),
    },
    {
      label: '[theme] 切换终端主题',
      hint: ctx.theme,
      run: () => actions.openPalette('theme'),
    },
    {
      label: '[agent] 指定执行分身',
      hint: ctx.specialist,
      run: () => actions.openPalette('agent'),
    },
    {
      label: '[ws] 设置目标代码仓',
      hint: ctx.workspace || 'local',
      run: actions.focusWorkspace,
    },
    {
      label: '[source] 按来源筛选会话',
      hint: ctx.sourceFilter || 'all',
      run: () => actions.openPalette('source'),
    },
    {
      label: archLabel,
      hint: 'toggle',
      run: actions.toggleArchived,
    },
    {
      label: '[archive] 归档当前会话',
      hint: '/archive',
      run: actions.archiveCurrent,
    },
    { label: '[logout] 退出登录', hint: '', run: actions.doLogout },
  ];
}

export function buildStarterPaletteItems(onPick) {
  return STARTERS.map((s) => ({
    section: 'prompts',
    label: '✦ ' + s.label,
    hint: s.tag,
    run: () => {
      onPick(s);
    },
  }));
}

export function buildSessionPaletteItems(
  model,
  rows,
  onSelect,
  serverQuery = '',
) {
  return rows.map((t) => {
    const dot = t.active_task_id ? '● ' : '○ ';
    const arch = t.archived_at ? ' · archived' : '';
    return {
      section: 'sessions',
      serverQuery,
      label: dot + (t.title || model.titleFor(t.thread_key)),
      hint: sourceLabel(t.source) + arch,
      run: () => {
        onSelect(t.thread_key);
      },
    };
  });
}
