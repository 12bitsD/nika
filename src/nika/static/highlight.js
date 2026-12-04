import { escapeHtml } from './escape.js';
import { VENDOR_REV } from './store.js';
import hljs from './vendor/hljs-core.js?v=20261204';
import plaintext from './vendor/hljs-plaintext.js?v=20261204';

const KNOWN_LANGS = new Set([
  'bash', 'css', 'diff', 'go', 'ini', 'javascript', 'json', 'markdown',
  'plaintext', 'python', 'rust', 'shell', 'sql', 'typescript', 'xml', 'yaml',
]);

const LANG_LOADERS = Object.freeze({
  ...Object.fromEntries(
    [...KNOWN_LANGS].map((lang) => [
      lang,
      () => import(`./vendor/hljs-${lang}.js?v=${VENDOR_REV}`),
    ]),
  ),
  plaintext: () => Promise.resolve({ default: plaintext }),
});

const LANG_ALIASES = Object.freeze({
  html: 'xml',
  htm: 'xml',
  js: 'javascript',
  jsx: 'javascript',
  py: 'python',
  sh: 'bash',
  text: 'plaintext',
  toml: 'ini',
  ts: 'typescript',
  tsx: 'typescript',
  txt: 'plaintext',
  vue: 'xml',
  xhtml: 'xml',
  yml: 'yaml',
  zsh: 'bash',
});

const loaded = new Set(['plaintext']);
const pending = new Map();
const listeners = new Set();

hljs.registerLanguage('plaintext', plaintext);

export function normalizeLang(lang) {
  const key = String(lang || '').trim().toLowerCase();
  const aliased = LANG_ALIASES[key] || key;
  return LANG_LOADERS[aliased] ? aliased : 'plaintext';
}

export function isHtmlLang(lang) {
  const key = String(lang || '').trim().toLowerCase();
  return key === 'html' || key === 'htm' || key === 'xhtml';
}

export function isLanguageLoaded(lang) {
  return loaded.has(normalizeLang(lang));
}

export function loadLanguage(lang) {
  const language = normalizeLang(lang);
  if (loaded.has(language)) {
    return Promise.resolve(language);
  }
  if (pending.has(language)) {
    return pending.get(language);
  }
  const task = LANG_LOADERS[language]()
    .then((mod) => {
      hljs.registerLanguage(language, mod.default);
      loaded.add(language);
      pending.delete(language);
      for (const fn of listeners) {
        fn(language);
      }
      return language;
    })
    .catch(() => {
      pending.delete(language);
      return 'plaintext';
    });
  pending.set(language, task);
  return task;
}

export function onLanguageLoaded(fn) {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export function highlightCode(code, lang) {
  const language = normalizeLang(lang);
  if (language === 'plaintext') {
    return escapeHtml(code);
  }
  if (!loaded.has(language)) {
    void loadLanguage(language);
    return escapeHtml(code);
  }
  try {
    return hljs.highlight(String(code), {
      language,
      ignoreIllegals: true,
    }).value;
  } catch {
    return escapeHtml(code);
  }
}
