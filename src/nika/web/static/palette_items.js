import { formatTime, sourceLabel } from './store.js';

export function fuzzyPathScore(query, path) {
  const q = String(query || '').trim().toLowerCase();
  const p = String(path || '');
  if (!q) {
    return 0;
  }
  const lower = p.toLowerCase();
  const baseIdx = Math.max(lower.lastIndexOf('/'), 0);
  let qi = 0;
  let score = 0;
  let prevHit = -2;
  for (let i = 0; i < lower.length && qi < q.length; i++) {
    if (lower[i] !== q[qi]) {
      continue;
    }
    score += 10;
    if (i === 0 || lower[i - 1] === '/') {
      score += i >= baseIdx ? 90 : 45;
    } else if (i > 0 && /[a-z]/.test(p[i - 1]) && /[A-Z]/.test(p[i])) {
      score += 25;
    }
    if (prevHit === i - 1) {
      score += 15;
    }
    score -= Math.min(i, 80) * 0.25;
    prevHit = i;
    qi += 1;
  }
  if (qi < q.length) {
    return -1;
  }
  if (lower.startsWith(q, baseIdx ? baseIdx + 1 : 0)) {
    score += 50;
  }
  return score - p.length * 0.1;
}

export function buildFilePaletteItems(files, query, { onOpen, onQuote } = {}) {
  const scored = [];
  for (const path of files || []) {
    const score = fuzzyPathScore(query, path);
    if (score >= 0) {
      scored.push({ path, score });
    }
  }
  scored.sort((a, b) => b.score - a.score || a.path.length - b.path.length || a.path.localeCompare(b.path));
  return scored.slice(0, 50).map(({ path }) => {
    const slash = path.lastIndexOf('/');
    return {
      label: slash >= 0 ? path.slice(slash + 1) : path,
      hint: slash >= 0 ? path.slice(0, slash) : path,
      path,
      run: () => onOpen?.(path),
      quote: () => onQuote?.(path),
    };
  });
}

export function buildSlashDefinitions(actions) {
  return [
    { cmd: '/new', desc: '新建 Web 会话', run: actions.newSession },
    {
      cmd: '/wish',
      desc: '破界许愿模式 (/wish 愿望或目标文件)',
      run: actions.startWish,
    },
    {
      cmd: '/btw',
      desc: '只读旁路快问 (/btw 问题，不打断主任务)',
      run: actions.startBtw,
    },
    {
      cmd: '/sessions',
      desc: '浏览并切换会话',
      run: actions.openSessions,
    },
    {
      cmd: '/files',
      desc: '搜索工作区文件 (⌘P)',
      run: () => actions.openPalette('files'),
    },
    {
      cmd: '/search',
      desc: '全局搜索消息与工具输出',
      run: () => actions.openPalette('search'),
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
    {
      cmd: '/compact',
      desc: '整理当前分身上下文（释放窗口）',
      run: actions.compactContext,
    },
    {
      cmd: '/clear',
      desc: '清空当前或指定分身上下文（如 /clear coder）',
      run: () => actions.clearContext?.(''),
    },
    { cmd: '/dashboard', desc: '打开看板 (盯盘 · 分身 · 记忆)', run: actions.openDashboard },
    { cmd: '/help', desc: '查看可用命令', run: actions.showHelp },
  ];
}

export function buildRootCommands(getContext, actions) {
  const ctx = getContext();
  const archLabel = ctx.showArchived ? '隐藏已归档会话' : '显示已归档会话';
  return [
    { section: '命令', label: '新建会话', hint: '/new', run: actions.newSession },
    {
      section: '命令',
      label: '全局搜索消息内容…',
      hint: '全文 / 工具输出',
      run: () => actions.openPalette('search'),
    },
    { label: '切换计划模式', hint: '/plan', run: actions.togglePlanMode },
    { label: '打开看板', hint: '/dashboard', run: actions.openDashboard },
    {
      label: '整理当前分身上下文',
      hint: '/compact',
      run: actions.compactContext,
    },
    {
      label: '清空当前分身上下文',
      hint: '/clear',
      run: () => actions.clearContext?.(''),
    },
    { label: '许愿模式', hint: '/wish', run: actions.startWish },
    {
      label: '浏览全部会话', hint: '/sessions',
      run: () => actions.openPalette('sessions'),
    },
    {
      label: '查找工作区文件', hint: '⌘P',
      run: () => actions.openPalette('files'),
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

export const SEARCH_CATEGORIES = [
  { id: 'all', label: '全部' },
  { id: 'message', label: '消息' },
  { id: 'attachment', label: '附件与产物' },
  { id: 'approval', label: '审批' },
  { id: 'error', label: '报错' },
];

const SEARCH_KIND_LABELS = {
  user: '提问',
  assistant: '回复',
  final: '回复',
  tool_call: '工具调用',
  tool_result: '工具输出',
  approval: '审批',
  attachment: '附件',
  artifact: '产物',
  error: '报错',
  event: '事件',
};

const MESSAGE_KINDS = new Set([
  'user',
  'assistant',
  'final',
  'tool_call',
  'tool_result',
]);

export function filterHitsByCategory(hits, category = 'all') {
  const list = Array.isArray(hits) ? hits : [];
  if (!category || category === 'all') {
    return list;
  }
  if (category === 'message') {
    return list.filter((h) => !h.kind || MESSAGE_KINDS.has(h.kind));
  }
  if (category === 'attachment') {
    return list.filter(
      (h) =>
        h.kind === 'attachment' ||
        h.kind === 'artifact' ||
        h.search_category === 'artifact' ||
        h.search_category === 'attachment',
    );
  }
  if (category === 'error' || category === 'artifact') {
    return list.filter(
      (h) => h.kind === category || h.search_category === category,
    );
  }
  return list.filter((h) => h.kind === category);
}

function searchKindLabel(hit) {
  const base = SEARCH_KIND_LABELS[hit?.kind] || hit?.kind || '消息';
  if (hit?.kind === 'attachment') {
    const raw = String(hit.attachment_type || hit.mime_type || '');
    const sub = {
      image: '图片',
      pdf: 'PDF',
      audio: '音频',
      video: '视频',
      code: '代码',
      text: '文本',
      file: '文件',
    }[raw.split('/')[0]] || raw.split('/')[0];
    return sub ? `${base}·${sub}` : base;
  }
  if (hit?.kind === 'approval' && hit.approval_action) {
    const sub = {
      granted: '已批准',
      approved: '已批准',
      rejected: '已拒绝',
      requested: '待拍板',
      cancelled: '已取消',
    }[hit.approval_action] || hit.approval_action;
    return `${base}·${sub}`;
  }
  return base;
}

function formatSearchMeta(hit) {
  const time = formatTime(hit?.occurred_at);
  const src = hit?.source ? sourceLabel(hit.source) : '';
  const arch = hit?.archived ? ' · 已归档' : '';
  return [time, src].filter(Boolean).join(' · ') + arch;
}

export function buildSearchPaletteItems(hits, query, onPick) {
  return (hits || []).map((hit) => {
    const kindLabel = searchKindLabel(hit);
    const spec = hit.specialist || 'main';
    const title = hit.thread_title || hit.title || hit.thread_key || '';
    return {
      label: `[${spec} · ${kindLabel}] ${title}`,
      snippet: hit.snippet || '',
      hl_start: hit.hl_start,
      hl_end: hit.hl_end,
      hint: formatSearchMeta(hit),
      kind: hit.kind || 'message',
      run: () => onPick(hit, query),
    };
  });
}
