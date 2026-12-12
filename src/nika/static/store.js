export const VENDOR_REV = '20261204';
export const DEFAULT_THREAD = 'web:default';
export const SYS_TURN = '__sys__';
export const TERMINAL_SYNC_STATES = new Set([
  'stopped', 'decided', 'interrupted', 'settled',
]);
export const APPROVAL_CLEAR_STATES = new Set(['decided', 'stopped']);
const API_THREADS = '/api/threads/';
const TITLE_MAX = 20;

export const IDS = {
  appView: 'appView',
  loginView: 'loginView',
  stopBtn: 'stopBtn',
  sendBtn: 'sendBtn',
  runState: 'runState',
  decisionBar: 'decisionBar',
  decisionPrompt: 'decisionPrompt',
  decisionBrief: 'decisionBrief',
  decisionNote: 'decisionNote',
  queueBar: 'queueBar',
  sideSearch: 'sideSearch',
  mSearch: 'mSearch',
  threadList: 'threadList',
  mThreadList: 'mThreadList',
  threadTitleBtn: 'threadTitleBtn',
  healthDot: 'healthDot',
  connState: 'connState',
  themeBtn: 'themeBtn',
  archToggleBtn: 'archToggleBtn',
  mArchToggleBtn: 'mArchToggleBtn',
};

export const STORAGE_KEYS = {
  theme: 'nika-theme',
  workspace: 'nika-ws',
  titles: 'nika-titles',
  sidebar: 'nika-sidebar-collapsed',
  lastThread: 'nika-last-thread',
  drawerClosed: 'nika-ws-drawer-closed',
  drawerWidth: 'nika-ws-drawer-width',
  diffMode: 'nika-diff-mode',
  sendMode: 'nika-send-mode',
};

export const THEMES = [
  {
    id: 'amber',
    label: '深色',
    hint: '暖炭黑 · 琥珀强调',
    bg: '#12100d',
    swatch: '#e8a84c',
    icon: 'moon',
  },
  {
    id: 'paper',
    label: '浅色',
    hint: '暖纸白 · 日间阅读',
    bg: '#f3efe6',
    swatch: '#e5dcc9',
    icon: 'sun',
  },
];

export function applyThemeName(name) {
  return THEMES.some((t) => t.id === name) ? name : THEMES[0].id;
}

export const AGENTS = ['main', 'coder', 'doc_research', 'top_talent', 'eval'];

export const SOURCES = [
  { id: '', label: '全部' },
  { id: 'web', label: 'Web' },
  { id: 'feishu', label: '飞书' },
  { id: 'cron', label: '定时' },
  { id: 'pocket', label: 'Pocket' },
];

const SOURCE_LABELS = {
  feishu_dm: '飞书私聊',
  feishu_thread: '飞书话题',
  feishu_comment: '文档评论',
  cron: '定时',
};

export const STARTERS = [
  {
    tag: 'main',
    label: '巡检 WorkWiki 与今日待办',
    prompt: '帮我巡检一下 WorkWiki 和今天的日程待办，挑最重要的 3 件事给我。',
  },
  {
    tag: 'main',
    label: '汇总 nika 最新 Issue 与进展',
    prompt: '看下 nika 仓库最新的 GitHub Issue 和最近提交，给我一个简明进展摘要。',
  },
  {
    tag: 'coder',
    label: '检查当前仓库改动并跑测试',
    prompt: '检查当前工作区的未提交改动，跑一遍相关测试并指出潜在回归风险。',
    ws: 'nika-bot',
  },
  {
    tag: 'doc_research',
    label: '整理飞书文档与会议纪要',
    prompt: '帮我查找今天相关的飞书文档或会议纪要，整理关键结论与待跟进项。',
  },
  {
    tag: 'top_talent',
    label: '挑战并审查我的技术方案',
    prompt: '请从反例、边界条件和长期维护成本角度挑战我的方案假设：\n\n方案草案：',
  },
];

export function threadActivity(row) {
  if (!row) {
    return {
      state: 'idle',
      running: 0,
      queued: 0,
      waiting: 0,
      hasWaiting: false,
      specs: [],
    };
  }
  if (row.activity_state) {
    const waiting = Number(row.waiting_count) || (row.has_waiting ? 1 : 0);
    return {
      state: row.activity_state,
      running: Number(row.running_count) || 0,
      queued: Number(row.queued_count) || 0,
      waiting,
      hasWaiting: Boolean(
        row.has_waiting || waiting > 0 || row.activity_state === 'waiting',
      ),
      specs: Array.isArray(row.running_specs)
        ? row.running_specs.filter(Boolean)
        : [],
    };
  }
  const running = row.active_task_id ? 1 : 0;
  return {
    state: running ? 'running' : 'idle',
    running,
    queued: 0,
    waiting: 0,
    hasWaiting: false,
    specs: [],
  };
}

export function threadStatusDot(row) {
  const act = threadActivity(row);
  if (act.state === 'running') {
    return '● ';
  }
  if (act.state === 'waiting') {
    return '! ';
  }
  if (act.state === 'queued') {
    return '◌ ';
  }
  return '○ ';
}

export function threadActivityLabel(row) {
  const act = threadActivity(row);
  const parts = [];
  if (act.running > 0) {
    parts.push(act.specs.length ? act.specs.join(',') + ' 运行中' : '运行中');
  } else if (act.queued > 0) {
    parts.push('排队 ' + act.queued);
  }
  if (act.hasWaiting) {
    parts.push('待拍板');
  }
  return parts.join(' · ');
}

export function applyThreadActivityPayload(row, detail) {
  if (!row || !detail || typeof detail !== 'object') {
    return false;
  }
  const running = Math.max(0, Number(detail.running) || 0);
  const queued = Math.max(0, Number(detail.queued) || 0);
  const waiting = Math.max(0, Number(detail.waiting) || 0);
  const specs = Array.isArray(detail.specs)
    ? detail.specs.map(String).filter(Boolean)
    : [];
  const state = running > 0
    ? 'running'
    : waiting > 0
      ? 'waiting'
      : queued > 0
        ? 'queued'
        : 'idle';
  const changed =
    row.activity_state !== state ||
    (Number(row.running_count) || 0) !== running ||
    (Number(row.queued_count) || 0) !== queued ||
    (Number(row.waiting_count) || 0) !== waiting ||
    JSON.stringify(row.running_specs || []) !== JSON.stringify(specs);
  row.activity_state = state;
  row.running_count = running;
  row.queued_count = queued;
  row.waiting_count = waiting;
  row.has_waiting = waiting > 0;
  row.running_specs = specs;
  if (state === 'idle') {
    row.active_task_id = null;
  }
  return changed;
}

export function mergeSlimActivityRow(row, slim) {
  if (!row || !slim || typeof slim !== 'object') {
    return false;
  }
  const before = JSON.stringify([
    row.activity_state,
    row.running_count,
    row.queued_count,
    row.waiting_count,
    row.has_waiting,
    row.running_specs,
    row.active_task_id,
  ]);
  if ('activity_state' in slim) {
    row.activity_state = slim.activity_state;
  }
  if ('running_count' in slim) {
    row.running_count = slim.running_count;
  }
  if ('queued_count' in slim) {
    row.queued_count = slim.queued_count;
  }
  if ('waiting_count' in slim) {
    row.waiting_count = slim.waiting_count;
  }
  if ('has_waiting' in slim) {
    row.has_waiting = slim.has_waiting;
  }
  if ('running_specs' in slim) {
    row.running_specs = slim.running_specs;
  }
  if ('active_task_id' in slim) {
    row.active_task_id = slim.active_task_id;
  } else if (slim.activity_state === 'idle') {
    row.active_task_id = null;
  }
  if (slim.updated_at && String(slim.updated_at) > String(row.updated_at || '')) {
    row.updated_at = slim.updated_at;
  }
  const after = JSON.stringify([
    row.activity_state,
    row.running_count,
    row.queued_count,
    row.waiting_count,
    row.has_waiting,
    row.running_specs,
    row.active_task_id,
  ]);
  return before !== after;
}


export function readJson(key, fallback) {
  try {
    return JSON.parse(localStorage.getItem(key) || '') || fallback;
  } catch (err) {
    return fallback;
  }
}

export function writeJson(key, value) {
  try {
    localStorage.setItem(key, JSON.stringify(value));
    return true;
  } catch (err) {
    return false;
  }
}

export function readText(key, fallback) {
  try {
    return localStorage.getItem(key) ?? fallback;
  } catch (err) {
    return fallback;
  }
}

export function writeText(key, value) {
  try {
    localStorage.setItem(key, value);
    return true;
  } catch (err) {
    return false;
  }
}

export function readSendMode() {
  const raw = readText(STORAGE_KEYS.sendMode, 'steer');
  return raw === 'queue' ? 'queue' : 'steer';
}

export function writeSendMode(mode) {
  const next = mode === 'queue' ? 'queue' : 'steer';
  writeText(STORAGE_KEYS.sendMode, next);
  return next;
}

export function threadApiUrl(threadKey, suffix) {
  return API_THREADS + encodeURIComponent(threadKey) + suffix;
}

export function sourceLabel(src) {
  return SOURCE_LABELS[src] || src || 'web';
}

export function truncateTitle(raw) {
  const cleaned = String(raw || '').trim().replace(/\s+/g, ' ');
  const chars = [...cleaned];
  if (chars.length <= TITLE_MAX) {
    return cleaned;
  }
  return chars.slice(0, TITLE_MAX - 1).join('').trimEnd() + '…';
}

export function promptTitle(prompt) {
  return truncateTitle(String(prompt || '').split('\n', 1)[0]);
}

let _timeFormatter = null;
const _timeMemo = new Map();
const TIME_MEMO_MAX = 2048;
let _dayBucket = '';
let _dayBucketAt = -Infinity;
let _dayBucketEnd = -Infinity;

function getTimeFormatter() {
  if (!_timeFormatter) {
    _timeFormatter =
      typeof Intl !== 'undefined' && typeof Intl.DateTimeFormat === 'function'
        ? new Intl.DateTimeFormat('zh-CN', {
            hour: '2-digit',
            minute: '2-digit',
            hour12: false,
          })
        : null;
  }
  return _timeFormatter;
}

function dayKeyOf(d) {
  return String(d.getFullYear()) + '-' + String(d.getMonth()) + '-' + String(d.getDate());
}

function currentDayBucket(nowMs) {
  if (!_dayBucket || nowMs < _dayBucketAt || nowMs >= _dayBucketEnd) {
    const now = new Date(nowMs);
    _dayBucket = dayKeyOf(now);
    _dayBucketAt = nowMs;
    _dayBucketEnd = new Date(
      now.getFullYear(),
      now.getMonth(),
      now.getDate() + 1,
    ).getTime();
  }
  return _dayBucket;
}

export function formatDayLabel(iso) {
  if (!iso) {
    return '';
  }
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) {
    return '';
  }
  return String(d.getFullYear()) + '/' + String(d.getMonth() + 1) + '/' + String(d.getDate());
}

export function formatTime(iso) {
  if (!iso) {
    return '';
  }
  const bucket = currentDayBucket(Date.now());
  const key = String(iso) + '|' + bucket;
  const cached = _timeMemo.get(key);
  if (cached !== undefined) {
    return cached;
  }
  const d = new Date(iso);
  let out = '';
  if (!Number.isNaN(d.getTime())) {
    if (dayKeyOf(d) === bucket) {
      const fmt = getTimeFormatter();
      out = fmt
        ? fmt.format(d)
        : d.toLocaleTimeString('zh-CN', {
            hour: '2-digit',
            minute: '2-digit',
            hour12: false,
          });
    } else {
      out = String(d.getMonth() + 1) + '/' + String(d.getDate());
    }
  }
  if (_timeMemo.size >= TIME_MEMO_MAX) {
    _timeMemo.clear();
  }
  _timeMemo.set(key, out);
  return out;
}
