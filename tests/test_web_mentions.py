"""Composer '@' mentions: lexical matrix, tokens, chips, and routing."""

from __future__ import annotations

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node

_PRELUDE = f"""
import {{ ComposerController }} from '{_STATIC}composer.js';
import {{ CommandPalette }} from '{_STATIC}palette.js';
import {{
  MentionController,
  findMentionTrigger,
  parseMentionTokens,
  formatMentionToken,
  tokenBeforeCaret,
  sanitizeMentionLabel,
}} from '{_STATIC}mentions.js';

function setup(hookOverrides = {{}}) {{
  const calls = {{ switches: [], api: [] }};
  const threads = [
    {{ thread_key: 'web:t1', title: '修复侧栏拖拽', source: 'web' }},
    {{ thread_key: 'web:t2', title: 'KMS 加密评审', source: 'web' }},
    {{
      thread_key: 'cron:daily', title: '每日复盘',
      source: 'cron', archived_at: '2026-01-01',
    }},
  ];
  const composer = makeComposer(ComposerController, {{
    workspaceApi: () => ({{
      setThread() {{}},
      fileIndex: async () => {{
        const r = await composer.hooks.api('/api/threads/web:t1/workspace/index', {{}});
        return r?.ok ? r.json() : null;
      }},
    }}),
    threads: () => threads,
    hideSlash: () => palette.hideSlash(),
    onSlashInput: (val) => palette.updateSlash(val),
    switchAgent: (spec) => {{
      calls.switches.push(spec);
      composer.setSpecialist(spec);
    }},
    api: async (url, opt) => {{
      calls.api.push({{ url, aborted: Boolean(opt?.signal?.aborted) }});
      if (url.includes('/workspace/index')) {{
        return {{
          ok: true,
          json: async () => ({{
            available: true,
            files: ['src/nika/composer.js', 'docs/设计 [v1].md'],
          }}),
        }};
      }}
      return {{ ok: true, json: async () => ({{ threads }}) }};
    }},
    ...hookOverrides,
  }});
  const palette = new CommandPalette(fakeDoc, makePaletteEls(), {{
    slashCommands: () => [
      {{ cmd: '/wish', desc: 'wish' }},
      {{ cmd: '/wiki', desc: 'wiki' }},
      {{ cmd: '/plan', desc: 'plan' }},
    ],
  }});
  const input = composer.input;
  input.setSelectionRange = function (s, e) {{
    this.selectionStart = s;
    this.selectionEnd = e;
  }};
  input.focus();
  composer.setSpecialist('main');
  const type = (text) => {{
    input.value = text;
    input.selectionStart = input.selectionEnd = text.length;
    composer.mention.noteInput();
    composer.updateChrome();
  }};
  return {{ composer, palette, input, calls, type }};
}}
const tick = (ms) => new Promise((r) => setTimeout(r, ms));
"""


def test_trigger_lexical_matrix() -> None:
    out = _run_node(
        _PRELUDE
        + r"""
const atEnd = [
  ['@', ''],
  [' @comp', 'comp'],
  ['帮我看下 @comp', 'comp'],
  ['帮我看下@comp', 'comp'],
  ['第一行\n@coder', 'coder'],
  ['（@文件', '文件'],
  ['【@a', 'a'],
  ['看下，@co', 'co'],
  ['👨‍👩‍👧‍👦 @', ''],
  ['@👩‍💻', '👩‍💻'],
  ['@中', '中'],
  ['/wish @comp', 'comp'],
  ['a@b.com', null],
  ['foo@bar', null],
  ['foo@', null],
  ['1@', null],
  ['_@', null],
  ['.@', null],
  ['/@', null],
  ['/@foo', null],
  ['@@', null],
  ['`@', null],
  ['`@code`', null],
  ['``@code``', null],
  ['```py\nx = "@coder"\n```', null],
  ['~~~\n@code\n~~~', null],
  ['```\n@a\n```\n@b', 'b'],
  ['e\u0301@', null],
  ['＠coder', null],
  ['@ coder', null],
  ['@co\nder', null],
  ['@[file:a.py]', null],
  ['看 @[file:a.py] 好', null],
  ['@[thread:web:1 | 标题]', null],
  ['@' + 'a'.repeat(81), null],
];
const bad = [];
for (const [text, want] of atEnd) {
  const got = findMentionTrigger(text, text.length);
  const q = got ? got.query : null;
  if (q !== want) bad.push({ text, want, got: q });
}
const mid = findMentionTrigger('@fo bar', 3);
if (!mid || mid.query !== 'fo' || mid.end !== 3) bad.push({ mid });
process.stdout.write(JSON.stringify({ bad, total: atEnd.length }));
"""
    )
    assert out["bad"] == [], out


def test_token_escape_roundtrip_and_parse() -> None:
    out = _run_node(
        _PRELUDE
        + """
const refs = [
  'src/nika/composer.js',
  'docs/设计 (v1).md',
  'a[b]c\\\\d.md',
  'a ] " b.py',
  'txt.py\\u202Efdp.lmth',
];
const fileRt = refs.map((ref) => {
  const raw = formatMentionToken({ kind: 'file', ref });
  const parsed = parseMentionTokens('看 ' + raw + ' 完');
  return parsed.length === 1 && parsed[0].ref === ref && !raw.includes('\\n');
});
const threadRaw = formatMentionToken({
  kind: 'thread', threadKey: 'web:123', title: '标题\\n第二行 [x] \\\\ y',
});
const tp = parseMentionTokens(threadRaw);
const mixed = parseMentionTokens(
  '@coder 看 @[file:src/a.py] @[thread:web:1 | 讨论 @eval] ' +
  '邮件 a@b.com foo@main @nobody @coder_x @main.com'
);
const sanitized = sanitizeMentionLabel('txt.py\\u202Efdp.lmth\\n\\u2067x');
process.stdout.write(JSON.stringify({
  fileRt, threadRaw, tp: tp.map((t) => [t.threadKey, t.title]),
  mixed: mixed.map((t) => [t.kind, t.id]),
  sanitized,
}));
"""
    )
    assert all(out["fileRt"]), out
    assert out["tp"] == [["web:123", "标题 第二行 [x] \\ y"]], out
    assert out["mixed"] == [
        ["agent", "agent:coder"],
        ["file", "file:src/a.py"],
        ["thread", "thread:web:1"],
    ], out
    assert "\\u202e" in out["sanitized"] and "\\u2067" in out["sanitized"]
    assert "\u202e" not in out["sanitized"]


def test_chips_backspace_dedup_and_agent_routing() -> None:
    out = _run_node(
        _PRELUDE
        + """
const { composer, input, calls, type } = setup();
// 1. Pick @coder from menu -> switches specialist to coder, remembers main
type('@cod');
const idx = composer.mention.items.findIndex((i) => i.agent === 'coder');
composer.mention.pick(idx);
const afterPick = {
  value: input.value,
  spec: composer.specialist,
  switches: [...calls.switches],
  chips: composer.mention.refBar.children.map((c) => c.dataset.mentionId),
};
// 2. Whole-token Backspace right after trailing space -> restores main
let prevented = false;
const handled = composer.mention.handleKey({
  key: 'Backspace', preventDefault: () => { prevented = true; },
});
const afterBackspace = {
  handled, prevented, value: input.value, spec: composer.specialist,
  chips: composer.mention.refBar.children.length,
};
// 3. Pick file -> dedup on second pick -> chip x removes it
type('看 @comp');
await tick(180);
const fIdx = composer.mention.items.findIndex(
  (i) => i.kind === 'file' && i.ref.endsWith('composer.js')
);
composer.mention.pick(fIdx);
const once = input.value;
type(once + '再引 @comp');
await tick(180);
const fIdx2 = composer.mention.items.findIndex(
  (i) => i.kind === 'file' && i.ref.endsWith('composer.js')
);
composer.mention.pick(fIdx2);
const afterDedup = {
  value: input.value, chips: composer.mention.refBar.children.length,
};
// Click chip x
const rmBtn = composer.mention.refBar.children[0].querySelector('button');
rmBtn.onclick({ preventDefault: () => {} });
const afterRm = {
  value: input.value, chips: composer.mention.refBar.children.length,
};
// 4. Manual specialist change is not clobbered on token delete
type('@coder 看');
calls.switches.length = 0;
composer.setSpecialist('eval');
composer.mention.removeToken(0);
const manualKept = { spec: composer.specialist, switches: [...calls.switches] };
// 5. Corrupting token text removes chip
type('看 @[file:a.py]');
const chipsBefore = composer.mention.refBar.children.length;
type('看 @[file:a.py');
const chipsAfter = composer.mention.refBar.children.length;
// 6. Typed @nobody never enters messageBody.specialist
composer.setSpecialist('main');
type('@nobody hello');
const body = composer.messageBody(input.value, []);
process.stdout.write(JSON.stringify({
  afterPick, afterBackspace, once, afterDedup, afterRm, manualKept,
  chipsBefore, chipsAfter, bodySpec: body.specialist,
}));
"""
    )
    assert out["afterPick"] == {
        "value": "@coder ",
        "spec": "coder",
        "switches": ["coder"],
        "chips": ["agent:coder"],
    }, out
    assert out["afterBackspace"] == {
        "handled": True,
        "prevented": True,
        "value": "",
        "spec": "main",
        "chips": 0,
    }, out
    assert out["once"] == "看 @[file:src/nika/composer.js] ", out
    want_dedup = {"value": out["once"] + "再引 ", "chips": 1}
    assert out["afterDedup"] == want_dedup, out
    assert out["afterRm"] == {"value": "看 再引 ", "chips": 0}, out
    assert out["manualKept"] == {"spec": "eval", "switches": []}, out
    assert out["chipsBefore"] == 1 and out["chipsAfter"] == 0
    assert out["bodySpec"] == "main"


def test_debounce_abort_stale_seq_and_mutex() -> None:
    out = _run_node(
        _PRELUDE
        + """
const pending = [];
const aborted = [];
const { composer, palette, input, calls, type } = setup({
  workspaceApi: () => ({
    setThread() {},
    fileIndex: () => new Promise((resolve) => pending.push({
      url: '/workspace/index?q=' + (composer.mention.trigger?.query || ''),
      resolve: async (r) => { const d = r.__raw ? r.__raw : (typeof r.json === "function" ? await r.json() : r); resolve({ files: (d.files || []).map((f) => (typeof f === "string" ? f : f.ref || f.path)) }); },
    })),
  }),
  api: (url, opt) => {
    opt?.signal?.addEventListener('abort', () => aborted.push(url));
    return new Promise((resolve) => pending.push({ url, resolve }));
  },
});
type('@c');
type('@co');
type('@com');
await tick(180);
const fileReqs = pending.filter(
  (p) => p.url.includes('/workspace/index')
);
const afterDebounce = fileReqs.map((p) => p.url);
void afterDebounce;
const stalePromise = Promise.resolve({
  ok: true,
  json: async () => ({
    files: [{ ref: 'stale_ne.js', name: 'stale_ne.js', dir: '' }],
  }),
});
for (const p of pending) { p.resolve(stalePromise); }
await tick(20);
// Out-of-order: '@ne' slow (un-abortable mock), '@new' fast
type('@ne');
await tick(180);
const slowPending = pending.filter(
  (p) => !p.resolved && p.url.includes('q=ne')
);
for (const p of pending) { p.resolved = true; }
type('@new');
await tick(180);
const fastPending = pending.filter((p) => !p.resolved);
for (const p of fastPending) {
  p.resolve({
    ok: true,
    json: async () => (p.url.includes('/workspace/index')
      ? { files: [{ ref: 'fresh_new.js', name: 'fresh_new.js', dir: '' }] }
      : { threads: [] }),
  });
}
await tick(20);
for (const p of slowPending) {
  p.resolve({
    ok: true,
    json: async () => (p.url.includes('/workspace/index')
      ? { files: [{ ref: 'stale_ne.js', name: 'stale_ne.js', dir: '' }] }
      : { threads: [] }),
  });
}
await tick(20);
const hasStale = composer.mention.menu.textContent.includes('stale_ne.js');
const hasFresh = composer.mention.menu.textContent.includes('fresh_new.js');
const mentionVisible = !composer.mention.menu.classList.contains('hidden');
const slashHiddenWhenMention =
  palette.els.slashMenu.classList.contains('hidden');
// Switch to slash command -> mention closes, slash opens
type('/pl');
const mentionHiddenOnSlash = composer.mention.menu.classList.contains('hidden');
const slashVisible = !palette.els.slashMenu.classList.contains('hidden');
// IME guard on slash menu: Escape/Tab/ArrowDown must NOT be swallowed
let slashImePrevented = false;
const slashHandledIme = palette.handleSlashKey({
  key: 'Escape', isComposing: true, keyCode: 229,
  preventDefault: () => { slashImePrevented = true; },
});
// IME guard on mention menu
type('@co');
composer.mention.setComposing(true);
let imePrevented = false;
const imeHandled = composer.mention.handleKey({
  key: 'Enter', isComposing: true, keyCode: 229,
  preventDefault: () => { imePrevented = true; },
});
const pendingDuringIme = pending.length;
composer.mention.setComposing(false);
// Esc dismisses without reopening on same caret
type('@co');
let escPrevented = false;
composer.mention.handleKey({
  key: 'Escape', preventDefault: () => { escPrevented = true; },
});
composer.mention.onCaretMove();
const staysClosed = composer.mention.menu.classList.contains('hidden');
process.stdout.write(JSON.stringify({
  reqCount: afterDebounce.length,
  abortedCount: aborted.length,
  hasStale, hasFresh, mentionVisible, slashHiddenWhenMention,
  mentionHiddenOnSlash, slashVisible,
  slashHandledIme, slashImePrevented, imeHandled, imePrevented,
  escPrevented, staysClosed,
}));
"""
    )
    assert out["reqCount"] == 1, out
    assert out["abortedCount"] >= 1, out
    assert out["hasStale"] is False and out["hasFresh"] is True, out
    assert out["mentionVisible"] is True
    assert out["slashHiddenWhenMention"] is True
    assert out["mentionHiddenOnSlash"] is True and out["slashVisible"] is True
    assert out["slashHandledIme"] is False and out["slashImePrevented"] is False
    assert out["imeHandled"] is False and out["imePrevented"] is False
    assert out["escPrevented"] is True and out["staysClosed"] is True


def test_send_409_and_cross_thread_draft_recovery() -> None:
    out = _run_node(
        _PRELUDE
        + """
const { composer, input } = setup();
composer.postMessage = async () => ({ accepted: false, status: 409, data: {} });
const raw =
  '@coder 看 @[file:repo/src/nika/composer.js] ' +
  '与 @[thread:web:t1 | 修复侧栏拖拽]';
composer.activateThread('web:a');
composer.setInputValue(raw);
input.setSelectionRange(raw.length, raw.length);
let cur = 'web:a';
await composer.submit('web:a', () => cur === 'web:a');
const after409 = {
  value: input.value,
  chips: composer.mention.refBar.children.map((c) => c.dataset.mentionId),
  spec: composer.specialist,
};
// Switch to T2, type another draft, switch back to T1
composer.activateThread('web:b');
composer.setInputValue('@eval T2 草稿 @[file:b.js]');
composer.activateThread('web:a');
const backA = {
  value: input.value,
  chips: composer.mention.refBar.children.map((c) => c.dataset.mentionId),
};
composer.activateThread('web:b');
const backB = {
  value: input.value,
  chips: composer.mention.refBar.children.map((c) => c.dataset.mentionId),
};
// In-flight 409 after switching thread must not pollute current thread
cur = 'web:b';
composer.setInputValue('B 当前输入');
let resolvePost;
composer.postMessage = () => new Promise((r) => { resolvePost = r; });
const p = composer.submit('web:b', () => cur === 'web:b');
await tick(10);
cur = 'web:a';
composer.activateThread('web:a');
resolvePost({ accepted: false, status: 409, data: {} });
await p;
const aUnpolluted = input.value;
composer.activateThread('web:b');
const bMerged = input.value;
process.stdout.write(JSON.stringify({
  after409, backA, backB, aUnpolluted, bMerged,
}));
"""
    )
    raw = (
        "@coder 看 @[file:repo/src/nika/composer.js] "
        "与 @[thread:web:t1 | 修复侧栏拖拽]"
    )
    assert out["after409"]["value"] == raw, out
    assert out["after409"]["chips"] == [
        "agent:coder",
        "file:repo/src/nika/composer.js",
        "thread:web:t1",
    ], out
    assert out["backA"]["value"] == raw
    assert out["backA"]["chips"] == out["after409"]["chips"]
    assert out["backB"]["value"] == "@eval T2 草稿 @[file:b.js]"
    assert out["backB"]["chips"] == ["agent:eval", "file:b.js"]
    assert out["aUnpolluted"] == raw
    assert "B 当前输入" in out["bMerged"]


def test_xss_and_steady_state_zero_dom_writes() -> None:
    out = _run_node(
        _PRELUDE
        + """
const { composer, input, type } = setup();
const evilFiles = [
  {
    ref: '<img src=x onerror="window.__xss=1">.py',
    name: '<img src=x onerror="window.__xss=1">.py', dir: '',
  },
  { ref: 'txt.py\\u202Efdp.lmth', name: 'txt.py\\u202Efdp.lmth', dir: '' },
];
composer.mention._fileCache.set('\\0@xss', { at: Date.now(), files: [] });
composer.mention._fileCache.set('\\0xss', { at: Date.now(), files: evilFiles });
type('@xss');
const menuHasImg = Boolean(composer.mention.menu.querySelector('img'));
const menuText = composer.mention.menu.textContent;
composer.mention.pick(0);
const chipHasImg = Boolean(composer.mention.refBar.querySelector('img'));
const chipHtml = composer.mention.refBar.innerHTML;
const chipText = composer.mention.refBar.textContent;
// Steady state: plain text without '@' must not touch menu/refBar DOM
composer.clear();
let menuWrites = 0;
let chipWrites = 0;
const menuEl = composer.mention.menu;
const barEl = composer.mention.refBar;
const origMenu = menuEl.replaceChildren.bind(menuEl);
const origBar = barEl.replaceChildren.bind(barEl);
menuEl.replaceChildren = (...a) => { menuWrites++; return origMenu(...a); };
barEl.replaceChildren = (...a) => { chipWrites++; return origBar(...a); };
for (let i = 0; i < 50; i++) {
  type('普通输入 hello world ' + 'x'.repeat(i));
}
process.stdout.write(JSON.stringify({
  menuHasImg, chipHasImg, chipHtml, menuText, chipText,
  xss: globalThis.window?.__xss ?? null,
  menuWrites, chipWrites,
}));
"""
    )
    assert out["menuHasImg"] is False and out["chipHasImg"] is False
    assert out["chipHtml"] == ""
    assert "<img src=x" in out["menuText"] and "\\u202e" in out["menuText"]
    assert "<img src=x" in out["chipText"]
    assert out["xss"] is None
    assert out["menuWrites"] == 0 and out["chipWrites"] == 0


def test_pick_agent_then_submit_keeps_target_specialist() -> None:
    out = _run_node(
        _PRELUDE
        + """
const sent = [];
const { composer, input, calls, type } = setup();
composer.postMessage = async (tk, body) => {
  sent.push(body);
  return { accepted: true, status: 200, data: { ok: true, task_id: 't1' } };
};
composer.activateThread('web:a');
type('@cod');
const idx = composer.mention.items.findIndex((i) => i.agent === 'coder');
composer.mention.pick(idx);
type('@coder 看下 @[file:repo/src/nika/composer.js]');
await composer.submit('web:a', () => true);
const afterSend = {
  bodySpec: sent[0]?.specialist,
  text: sent[0]?.text,
  uiSpec: composer.specialist,
  switches: [...calls.switches],
};
// Typing full '@eval' and picking must NOT dedup-delete the query itself
type('@eval');
const fullIdx = composer.mention.items.findIndex((i) => i.agent === 'eval');
composer.mention.pick(fullIdx);
const afterFullPick = { value: input.value, spec: composer.specialist };
composer.clear();
// Now pick @eval and delete before sending -> reverts to coder
type('@eva');
const idx2 = composer.mention.items.findIndex((i) => i.agent === 'eval');
composer.mention.pick(idx2);
composer.mention.removeToken(0);
const afterDelete = { uiSpec: composer.specialist };
process.stdout.write(JSON.stringify({
  afterSend, afterFullPick, afterDelete,
}));
"""
    )
    assert out["afterSend"] == {
        "bodySpec": "coder",
        "text": "@coder 看下 @[file:repo/src/nika/composer.js]",
        "uiSpec": "coder",
        "switches": ["coder"],
    }, out
    assert out["afterFullPick"] == {
        "value": "@eval ", "spec": "eval"
    }, out
    assert out["afterDelete"] == {"uiSpec": "coder"}, out


def test_inflight_send_does_not_wipe_next_mention_routing() -> None:
    out = _run_node(
        _PRELUDE
        + """
const tick10 = () => new Promise((r) => setTimeout(r, 10));
const pickAgent = (composer, input, q, agent) => {
  input.value = q;
  input.setSelectionRange(q.length, q.length);
  composer.mention.noteInput();
  composer.updateChrome();
  const i = composer.mention.items.findIndex((it) => it.agent === agent);
  composer.mention.pick(i);
};

// Case 1: same thread, send #1 (@coder) in flight, pick @eval for #2
const r1 = await (async () => {
  const { composer, input } = setup();
  composer.activateThread('web:a');
  pickAgent(composer, input, '@cod', 'coder');
  let resolve1;
  composer.postMessage = () => new Promise((r) => { resolve1 = r; });
  const p1 = composer.submit('web:a', () => true);
  await tick10();
  pickAgent(composer, input, '@ev', 'eval');
  resolve1({ accepted: true, status: 200, data: { ok: true, task_id: 'k1' } });
  await p1;
  composer.mention.removeToken(0);
  return { spec: composer.specialist, val: input.value };
})();

// Case 2: cross-thread in-flight completion must not wipe T2's @eval
const r2 = await (async () => {
  const { composer, input } = setup();
  composer.activateThread('web:a');
  pickAgent(composer, input, '@cod', 'coder');
  let cur = 'web:a';
  let resolve1;
  composer.postMessage = () => new Promise((r) => { resolve1 = r; });
  const p1 = composer.submit('web:a', () => cur === 'web:a');
  await tick10();
  cur = 'web:b';
  composer.setSpecialist('main');
  composer.activateThread('web:b');
  pickAgent(composer, input, '@ev', 'eval');
  resolve1({ accepted: true, status: 200, data: { ok: true, task_id: 'k1' } });
  await p1;
  composer.mention.removeToken(0);
  return { spec: composer.specialist };
})();

// Case 3: 409 merges '@coder first' with in-progress '@eval '
const r3 = await (async () => {
  const { composer, input } = setup();
  composer.activateThread('web:a');
  pickAgent(composer, input, '@cod', 'coder');
  input.value = '@coder first';
  input.setSelectionRange(input.value.length, input.value.length);
  let resolve1;
  composer.postMessage = () => new Promise((r) => { resolve1 = r; });
  const p1 = composer.submit('web:a', () => true);
  await tick10();
  pickAgent(composer, input, '@ev', 'eval');
  resolve1({ accepted: false, status: 409, data: {} });
  await p1;
  const merged = input.value;
  const evalIdx = parseMentionTokens(input.value).findIndex(
    (t) => t.agent === 'eval'
  );
  composer.mention.removeToken(evalIdx);
  const afterEvalRm = composer.specialist;
  composer.mention.removeToken(0);
  return { merged, afterEvalRm, afterAllRm: composer.specialist };
})();

process.stdout.write(JSON.stringify({ r1, r2, r3 }));
"""
    )
    assert out["r1"] == {"spec": "coder", "val": ""}, out
    assert out["r2"] == {"spec": "main"}, out
    assert out["r3"] == {
        "merged": "@coder first\n@eval ",
        "afterEvalRm": "coder",
        "afterAllRm": "main",
    }, out


def test_code_blocks_are_excluded_from_chips_backspace_and_routing() -> None:
    out = _run_node(
        _PRELUDE
        + r"""
const fenced = '看这个：\n```python\n@coder\n@eval\ndef f(): pass\n```';
const inline = '用 `foo @main` 和 ``bar @eval`` 包起来 @coder';
const parsedFenced = parseMentionTokens(fenced).map((t) => t.raw);
const parsedInline = parseMentionTokens(inline).map((t) => t.raw);
const caretInFence = fenced.indexOf('@eval') + 5;
const bsInFence = tokenBeforeCaret(fenced, caretInFence);

const { composer, input } = setup();
composer.activateThread('web:a');
input.value = '@cod';
input.setSelectionRange(4, 4);
composer.mention.noteInput();
composer.updateChrome();
const idx = composer.mention.items.findIndex((i) => i.agent === 'coder');
composer.mention.pick(idx);
input.value = '@coder look:\n```py\n@main\n```';
input.setSelectionRange(input.value.length, input.value.length);
composer.updateChrome();
const chipsBefore = composer.mention.refBar.children.map(
  (c) => c.dataset.mentionId
);
composer.mention.removeToken(0);
const specAfterRemove = composer.specialist;

// Perf: large code-heavy text must parse in linear time
const big = ('```py\n' + '@coder\n'.repeat(400) + '```\n@eval ok\n').repeat(30);
const t0 = performance.now();
const bigCount = parseMentionTokens(big).length;
const elapsed = performance.now() - t0;
process.stdout.write(JSON.stringify({
  parsedFenced, parsedInline, bsInFence, chipsBefore, specAfterRemove,
  bigCount, elapsed,
}));
"""
    )
    assert out["parsedFenced"] == [], out
    assert out["parsedInline"] == ["@coder"], out
    assert out["bsInFence"] is None, out
    assert out["chipsBefore"] == ["agent:coder"], out
    assert out["specAfterRemove"] == "main", out
    assert out["bigCount"] == 30 and out["elapsed"] < 200, out


def test_idle_409_restore_keeps_agent_routing_for_chip_delete() -> None:
    out = _run_node(
        _PRELUDE
        + """
const { composer, input } = setup();
composer.activateThread('web:a');
input.value = '@cod';
input.setSelectionRange(4, 4);
composer.mention.noteInput();
composer.updateChrome();
const idx = composer.mention.items.findIndex((i) => i.agent === 'coder');
composer.mention.pick(idx);
input.value = '@coder hello';
input.setSelectionRange(input.value.length, input.value.length);
composer.postMessage = async () => ({ accepted: false, status: 409, data: {} });
await composer.submit('web:a', () => true);
const restored = input.value;
composer.mention.removeToken(0);
const afterDelete = composer.specialist;

// Network failure variant
input.value = '@cod';
input.setSelectionRange(4, 4);
composer.mention.noteInput();
composer.updateChrome();
const cIdx = composer.mention.items.findIndex((i) => i.agent === 'coder');
composer.mention.pick(cIdx);
input.value = '@coder net';
input.setSelectionRange(input.value.length, input.value.length);
composer.postMessage = async () => { throw new TypeError('Failed to fetch'); };
await composer.submit('web:a', () => true);
composer.mention.removeToken(0);
const afterNetDelete = composer.specialist;
process.stdout.write(JSON.stringify({ restored, afterDelete, afterNetDelete }));
"""
    )
    assert out == {
        "restored": "@coder hello",
        "afterDelete": "main",
        "afterNetDelete": "main",
    }, out
