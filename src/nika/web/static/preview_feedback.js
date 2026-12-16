import { worktreeScopeNote } from './diff_annotations.js';

// Controlled preview feedback bridge: explicit element picking and opt-in error-to-draft.
// The bridge script is byte-for-byte constant so CSP can pin it by SHA-256 when
// document scripts are disabled; no same-origin access is ever granted.

export const PREVIEW_BRIDGE_SCRIPT =
  '(() => {' +
  'const meta = document.querySelector("meta[name=\\"nika-preview-channel\\"]");' +
  'const channel = meta ? String(meta.getAttribute("content") || "") : "";' +
  'if (!channel) return;' +
  'let active = meta.getAttribute("data-picker") === "1";' +
  'let overlay = null;' +
  'let hover = null;' +
  'let raf = 0;' +
  'let reporting = false;' +
  'const seen = new Set();' +
  'const SKIP = new Set([' +
  '"HTML","BODY","HEAD","SCRIPT","STYLE","NOSCRIPT","TEMPLATE",' +
  '"INPUT","TEXTAREA","SELECT","OPTION","IFRAME","OBJECT","EMBED"]);' +
  'const send = (type, extra) => {' +
  'parent.postMessage(Object.assign({ source: "nika-preview", channel, type }, extra || {}), "*");' +
  '};' +
  'const clip = (v, max) => {' +
  'const s = String(v == null ? "" : v).replace(/[\\u0000-\\u001f\\u007f]+/g, " ").replace(/\\s+/g, " ").trim();' +
  'return s.length > max ? s.slice(0, max - 1) + "\\u2026" : s;' +
  '};' +
  'const report = (message, line, col) => {' +
  'if (reporting || seen.size >= 5) return;' +
  'reporting = true;' +
  'try {' +
  'const msg = clip(message || "Script error", 280) || "Script error";' +
  'const ln = Math.max(0, Math.min(1000000, Math.trunc(Number(line) || 0)));' +
  'const cn = Math.max(0, Math.min(10000, Math.trunc(Number(col) || 0)));' +
  'const key = msg + ":" + ln + ":" + cn;' +
  'if (!seen.has(key)) { seen.add(key); send("error", { message: msg, line: ln, col: cn }); }' +
  '} finally { reporting = false; }' +
  '};' +
  'const targetOf = (node) => {' +
  'let el = node && node.nodeType === 1 ? node : node && node.parentElement;' +
  'while (el) {' +
  'if (el === overlay) return null;' +
  'if (SKIP.has(el.tagName) || el.isContentEditable) return null;' +
  'if (el.closest("input,textarea,select,[contenteditable]")) return null;' +
  'return el;' +
  '}' +
  'return null;' +
  '};' +
  'const textOf = (el) => {' +
  'const walker = document.createTreeWalker(el, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, {' +
  'acceptNode(n) {' +
  'if (n.nodeType === 3) return NodeFilter.FILTER_ACCEPT;' +
  'if (n === el) return NodeFilter.FILTER_SKIP;' +
  'if (SKIP.has(n.tagName) || n.hidden || n.isContentEditable || n.getAttribute("aria-hidden") === "true") {' +
  'return NodeFilter.FILTER_REJECT;' +
  '}' +
  'return NodeFilter.FILTER_SKIP;' +
  '}' +
  '});' +
  'let out = "";' +
  'let cur = walker.nextNode();' +
  'while (cur && out.length < 120) {' +
  'out += " " + (cur.nodeValue || "");' +
  'cur = walker.nextNode();' +
  '}' +
  'return clip(out, 80);' +
  '};' +
  'const safeIdent = (v, max) => {' +
  'const s = String(v || "");' +
  'return s.length <= max && /^[A-Za-z_][A-Za-z0-9_-]*$/.test(s) ? s : "";' +
  '};' +
  'const describe = (el) => {' +
  'const tag = el.tagName.toLowerCase();' +
  'const id = safeIdent(el.getAttribute("id"), 64);' +
  'if (id) return { tag, id, selector: tag + "#" + id, text: textOf(el) };' +
  'const cls = Array.from(el.classList || []).map((c) => safeIdent(c, 48)).filter(Boolean).slice(0, 2);' +
  'if (cls.length) return { tag, id: "", selector: tag + "." + cls.join("."), text: textOf(el) };' +
  'const parts = [];' +
  'let cur = el;' +
  'while (cur && cur.nodeType === 1 && cur.tagName !== "BODY" && parts.length < 3) {' +
  'let part = cur.tagName.toLowerCase();' +
  'const parent = cur.parentElement;' +
  'if (parent) {' +
  'const same = Array.from(parent.children).filter((s) => s.tagName === cur.tagName);' +
  'if (same.length > 1) part += ":nth-of-type(" + (same.indexOf(cur) + 1) + ")";' +
  '}' +
  'parts.unshift(part);' +
  'cur = parent;' +
  '}' +
  'return { tag, id: "", selector: parts.join(" > ") || tag, text: textOf(el) };' +
  '};' +
  'const ensureOverlay = () => {' +
  'if (overlay && overlay.isConnected) return overlay;' +
  'overlay = document.createElement("div");' +
  'overlay.setAttribute("data-nika-preview-overlay", "");' +
  'overlay.style.cssText = "position:fixed;pointer-events:none;z-index:2147483647;box-sizing:border-box;' +
  'border:2px solid #2563eb;background:rgba(37,99,235,0.14);display:none;";' +
  '(document.body || document.documentElement).appendChild(overlay);' +
  'return overlay;' +
  '};' +
  'const paint = (el) => {' +
  'if (!active || !el) { if (overlay) overlay.style.display = "none"; return; }' +
  'const box = ensureOverlay();' +
  'const r = el.getBoundingClientRect();' +
  'box.style.display = "block";' +
  'box.style.left = r.left + "px";' +
  'box.style.top = r.top + "px";' +
  'box.style.width = r.width + "px";' +
  'box.style.height = r.height + "px";' +
  '};' +
  'const setActive = (next, ack) => {' +
  'active = Boolean(next);' +
  'document.documentElement.style.cursor = active ? "crosshair" : "";' +
  'if (active) { ensureOverlay(); } else { hover = null; paint(null); }' +
  'if (ack) send("picker-state", { active });' +
  '};' +
  'window.addEventListener("error", (ev) => {' +
  'if (!ev || !ev.message) return;' +
  'report(ev.message, ev.lineno, ev.colno);' +
  '});' +
  'window.addEventListener("unhandledrejection", (ev) => {' +
  'const r = ev && ev.reason;' +
  'report(r && r.message ? r.message : String(r || "Unhandled rejection"), 0, 0);' +
  '});' +
  'window.addEventListener("pointermove", (ev) => {' +
  'if (!active) return;' +
  'hover = targetOf(ev.target);' +
  'if (!raf) raf = requestAnimationFrame(() => { raf = 0; paint(hover); });' +
  '}, true);' +
  'window.addEventListener("scroll", () => { if (active && hover) paint(hover); }, true);' +
  'const swallow = (ev) => {' +
  'if (!active) return;' +
  'ev.preventDefault();' +
  'ev.stopPropagation();' +
  '};' +
  'window.addEventListener("pointerdown", swallow, true);' +
  'window.addEventListener("mousedown", swallow, true);' +
  'window.addEventListener("click", swallow, true);' +
  'window.addEventListener("pointerup", (ev) => {' +
  'if (!active) return;' +
  'ev.preventDefault();' +
  'ev.stopPropagation();' +
  'const el = targetOf(document.elementFromPoint(ev.clientX, ev.clientY));' +
  'if (!el) { send("pick-empty", {}); return; }' +
  'send("pick", describe(el));' +
  '}, true);' +
  'window.addEventListener("keydown", (ev) => {' +
  'if (active && ev.key === "Escape") {' +
  'ev.preventDefault();' +
  'ev.stopPropagation();' +
  'setActive(false);' +
  'send("picker-off", {});' +
  '}' +
  '}, true);' +
  'window.addEventListener("message", (ev) => {' +
  'if (ev.source !== parent) return;' +
  'const d = ev.data;' +
  'if (!d || d.source !== "nika-preview-host" || d.channel !== channel) return;' +
  'if (d.type === "picker") setActive(d.active, true);' +
  '});' +
  'const boot = () => {' +
  'if (active) setActive(true, false);' +
  'send("ready", { active });' +
  '};' +
  'if (document.readyState === "loading") {' +
  'document.addEventListener("DOMContentLoaded", boot, { once: true });' +
  '} else { boot(); }' +
  '})();';

// SHA-256 (base64) of PREVIEW_BRIDGE_SCRIPT; verified by unit test and pinned in CSP
// when element picking is enabled while document scripts remain disabled.
export const PREVIEW_BRIDGE_SHA256 = 'HHeKgE9zQR0bVl5USTVQhH3J9ikAQLouJnEipmeUJoE=';

export const MAX_PREVIEW_ERRORS = 5;

export function newPreviewChannel() {
  const c = globalThis.crypto;
  if (c?.randomUUID) {
    return c.randomUUID().replace(/-/g, '');
  }
  if (c?.getRandomValues) {
    const buf = new Uint8Array(16);
    c.getRandomValues(buf);
    return Array.from(buf, (b) => b.toString(16).padStart(2, '0')).join('');
  }
  return '';
}

function escapeBridgeAttr(value) {
  return String(value || '').replace(/[&<>"']/g, (ch) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]
  ));
}

export function buildPreviewBridgeHead({ channel, picker = false } = {}) {
  if (!channel || PREVIEW_BRIDGE_SCRIPT.includes('</script')) {
    return '';
  }
  return (
    '<meta name="nika-preview-channel" content="' +
    escapeBridgeAttr(channel) +
    '" data-picker="' +
    (picker ? '1' : '0') +
    '"><script>' +
    PREVIEW_BRIDGE_SCRIPT +
    '</script>'
  );
}

export function buildPreviewBridgeCsp(baseCsp) {
  return baseCsp + "; script-src 'sha256-" + PREVIEW_BRIDGE_SHA256 + "'";
}

function cleanInline(value, max) {
  return String(value == null ? '' : value)
    .replace(/[\u0000-\u001f\u007f]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, max);
}

export function parsePreviewBridgeMessage(
  data,
  { expectedSource, actualSource, channel } = {},
) {
  if (
    !expectedSource ||
    !actualSource ||
    actualSource !== expectedSource ||
    !channel ||
    channel.length < 16 ||
    !data ||
    typeof data !== 'object' ||
    Array.isArray(data) ||
    data.source !== 'nika-preview' ||
    data.channel !== channel
  ) {
    return null;
  }
  switch (data.type) {
    case 'ready':
      return { type: 'ready', active: Boolean(data.active) };
    case 'picker-state':
      return { type: 'picker-state', active: Boolean(data.active) };
    case 'picker-off':
      return { type: 'picker-off' };
    case 'pick-empty':
      return { type: 'pick-empty' };
    case 'pick': {
      const tag = cleanInline(data.tag, 32).toLowerCase();
      if (!/^[a-z][a-z0-9-]{0,31}$/.test(tag)) {
        return null;
      }
      const selector = cleanInline(data.selector, 140) || tag;
      const rawId = cleanInline(data.id, 64);
      const id = /^[A-Za-z_][A-Za-z0-9_-]{0,63}$/.test(rawId) ? rawId : '';
      const text = cleanInline(data.text, 100);
      return { type: 'pick', tag, selector, id, text };
    }
    case 'error': {
      const message = cleanInline(data.message, 300);
      if (!message) {
        return null;
      }
      const line = Math.max(0, Math.min(1000000, Math.trunc(Number(data.line) || 0)));
      const col = Math.max(0, Math.min(10000, Math.trunc(Number(data.col) || 0)));
      return { type: 'error', message, line, col };
    }
    default:
      return null;
  }
}

export function findUniqueIdLine(sourceText, id) {
  if (!id || !/^[A-Za-z_][A-Za-z0-9_-]{0,63}$/.test(id)) {
    return 0;
  }
  const esc = id.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const re = new RegExp('\\sid\\s*=\\s*(["\'])' + esc + '\\1', 'g');
  const text = String(sourceText || '');
  const first = re.exec(text);
  if (!first || re.test(text)) {
    return 0;
  }
  let line = 1;
  for (let i = 0; i < first.index; i += 1) {
    if (text.charCodeAt(i) === 10) {
      line += 1;
    }
  }
  return line;
}

function quoteVisible(text) {
  return '（可见文字："' + text.replace(/"/g, "'") + '"）';
}

export function formatElementPickDraft(
  pick,
  { path = '', name = '', isFile = true, sourceText = '', worktreePath = '' } = {},
) {
  let location = '';
  if (isFile && path) {
    const line = findUniqueIdLine(sourceText, pick.id);
    location = '`' + path + (line ? '#L' + line : '') + '`';
  } else {
    location =
      '内联 HTML 片段' +
      (name ? ' `' + name + '`' : '') +
      '（无工作区文件路径）';
  }
  const elDesc =
    '`' + (pick.selector || pick.tag) + '`' +
    (pick.text ? quoteVisible(pick.text) : '');
  return '修改 ' + location + ' 中的 ' + elDesc + worktreeScopeNote(worktreePath) + '：';
}

export function formatPreviewErrorsDraft(
  errors,
  { path = '', name = '', isFile = true, worktreePath = '' } = {},
) {
  const items = (Array.isArray(errors) ? errors : []).slice(0, MAX_PREVIEW_ERRORS);
  if (!items.length) {
    return '';
  }
  const where = isFile && path
    ? '`' + path + '`'
    : '内联 HTML 片段' + (name ? ' `' + name + '`' : '');
  const lines = [
    '请排查并修复以下预览报错（' + where + '）' + worktreeScopeNote(worktreePath) + '：',
    '',
  ];
  items.forEach((item, idx) => {
    if (typeof item === 'string') {
      lines.push(String(idx + 1) + '. ' + cleanInline(item, 300));
      return;
    }
    const msg = cleanInline(item?.message || '预览报错', 300);
    const loc = item?.line ? '（第 ' + item.line + ' 行）' : '';
    lines.push(String(idx + 1) + '. ' + msg + loc);
  });
  return lines.join('\n') + '\n';
}
