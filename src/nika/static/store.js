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

export function formatTime(iso) {
  if (!iso) {
    return '';
  }
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) {
    return '';
  }
  if (new Date().toDateString() === d.toDateString()) {
    return d.toLocaleTimeString('zh-CN', {
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    });
  }
  return String(d.getMonth() + 1) + '/' + String(d.getDate());
}
