import { escapeHtml } from './escape.js';
import hljs from './vendor/hljs-core.js';
import bash from './vendor/hljs-bash.js';
import css from './vendor/hljs-css.js';
import diff from './vendor/hljs-diff.js';
import go from './vendor/hljs-go.js';
import ini from './vendor/hljs-ini.js';
import javascript from './vendor/hljs-javascript.js';
import json from './vendor/hljs-json.js';
import markdown from './vendor/hljs-markdown.js';
import plaintext from './vendor/hljs-plaintext.js';
import python from './vendor/hljs-python.js';
import rust from './vendor/hljs-rust.js';
import shell from './vendor/hljs-shell.js';
import sql from './vendor/hljs-sql.js';
import typescript from './vendor/hljs-typescript.js';
import xml from './vendor/hljs-xml.js';
import yaml from './vendor/hljs-yaml.js';

const GRAMMARS = Object.freeze({
  bash,
  css,
  diff,
  go,
  ini,
  javascript,
  json,
  markdown,
  plaintext,
  python,
  rust,
  shell,
  sql,
  typescript,
  xml,
  yaml,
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

for (const [name, grammar] of Object.entries(GRAMMARS)) {
  hljs.registerLanguage(name, grammar);
}

export function normalizeLang(lang) {
  const key = String(lang || '').trim().toLowerCase();
  const aliased = LANG_ALIASES[key] || key;
  return GRAMMARS[aliased] ? aliased : 'plaintext';
}

export function isHtmlLang(lang) {
  const key = String(lang || '').trim().toLowerCase();
  return key === 'html' || key === 'htm' || key === 'xhtml';
}

export function highlightCode(code, lang) {
  const language = normalizeLang(lang);
  if (language === 'plaintext') {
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
