import { STARTERS, sourceLabel } from './store.js';

export function buildSlashDefinitions(actions) {
  return [
    { cmd: '/new', desc: '新建 Web 会话', run: actions.newSession },
    {
      cmd: '/wish',
      desc: '破界许愿模式 (/wish 愿望或目标文件)',
      run: actions.startWish,
    },
    {
      cmd: '/sessions',
      desc: '浏览并切换会话',
      run: actions.openSessions,
    },
    {
      cmd: '/theme',
      desc: '切换主题 (/theme amber)',
      run: () => actions.openPalette('theme'),
    },
    {
      cmd: '/agent',
      desc: '指定分身 (/agent coder)',
      run: () => actions.openPalette('agent'),
    },
    {
      cmd: '/ws',
      desc: '设置目标仓库 (/ws nika-bot)',
      run: actions.focusWorkspace,
    },
    {
      cmd: '/model',
      desc: '切换当前分身模型 (/model k28)',
      run: () => actions.openPalette('model'),
    },
    {
      cmd: '/archive',
      desc: '归档当前会话',
      run: actions.archiveCurrent,
    },
    { cmd: '/stop', desc: '停止当前运行任务', run: actions.stopCurrent },
    { cmd: '/dashboard', desc: '打开看板 (盯盘 · 分身 · 记忆)', run: actions.openDashboard },
    { cmd: '/help', desc: '查看可用命令', run: actions.showHelp },
  ];
}

export function buildRootCommands(getContext, actions) {
  const ctx = getContext();
  const archLabel = ctx.showArchived ? '隐藏已归档会话' : '显示已归档会话';
  return [
    { section: '命令', label: '新建会话', hint: '/new', run: actions.newSession },
    { label: '切换计划模式', hint: '/plan', run: actions.togglePlanMode },
    { label: '打开看板', hint: '/dashboard', run: actions.openDashboard },
    { label: '许愿模式', hint: '/wish', run: actions.startWish },
    {
      label: '浏览全部会话', hint: '/sessions',
      run: () => actions.openPalette('sessions'),
    },
    {
      label: '切换界面主题', hint: ctx.theme,
      run: () => actions.openPalette('theme'),
    },
    {
      label: '指定执行分身', hint: ctx.specialist,
      run: () => actions.openPalette('agent'),
    },
    {
      label: '设置目标代码仓', hint: ctx.workspace || '本地',
      run: actions.focusWorkspace,
    },
    {
      label: '切换当前分身模型', hint: '/model',
      run: () => actions.openPalette('model'),
    },
    {
      label: '按来源筛选会话', hint: ctx.sourceFilter || '全部',
      run: () => actions.openPalette('source'),
    },
    { label: archLabel, hint: '归档', run: actions.toggleArchived },
    { label: '归档当前会话', hint: '/archive', run: actions.archiveCurrent },
    { label: '退出登录', hint: '', run: actions.doLogout },
  ];
}

export function buildModelPaletteItems(
  data,
  role,
  { onSwitch, onConfigure },
) {
  const items = (data.available || []).map((m) => ({
    label:
      (m.alias === data.model ? '● ' : '○ ') +
      m.alias +
      ' · ' +
      m.model_id +
      (m.alias === data.model ? ' (当前)' : ''),
    hint: role + (m.vision ? ' · 视觉' : ''),
    run: () => onSwitch(m.alias),
  }));
  items.push({
    section: '管理',
    label: '＋ 配置模型…',
    hint: '从网关添加 / 设默认',
    run: () => onConfigure(),
  });
  return items;
}

export function buildStarterPaletteItems(onPick) {
  return STARTERS.map((s) => ({
    section: '快捷指令',
    label: s.label,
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
    const arch = t.archived_at ? ' · 已归档' : '';
    return {
      section: '会话',
      serverQuery,
      label: dot + (t.title || model.titleFor(t.thread_key)),
      hint: sourceLabel(t.source) + arch,
      run: () => {
        onSelect(t.thread_key);
      },
    };
  });
}
