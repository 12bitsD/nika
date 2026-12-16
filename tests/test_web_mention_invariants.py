"""Exhaustive BFS over real Composer + MentionController + CommandPalette.

Replays event paths from the initial state against the actual ES modules
with a deterministic fake clock, checking INV-1..INV-8 on every transition.
"""

from __future__ import annotations

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_formal_bfs_mention_composer_invariants() -> None:
    out = _run_node(
        f"""
import {{ ComposerController }} from '{_STATIC}composer.js';
import {{ CommandPalette }} from '{_STATIC}palette.js';
import {{ parseMentionTokens }} from '{_STATIC}mentions.js';

const ACTIONS = [
  'TypeAt', 'TypeSlash', 'ImeStart', 'ImeEnd', 'Esc',
  'Enter', 'SwitchThread', 'RespArrive', 'Send409',
];

function makeWorld() {{
  let now = 1000;
  let nextTimer = 1;
  const timers = new Map();
  globalThis.setTimeout = (fn, ms) => {{
    const id = nextTimer++;
    timers.set(id, {{ fn, at: now + (ms || 0) }});
    return id;
  }};
  globalThis.clearTimeout = (id) => timers.delete(id);
  const advance = (ms) => {{
    now += ms;
    for (const [id, t] of [...timers.entries()]) {{
      if (t.at <= now) {{ timers.delete(id); t.fn(); }}
    }}
  }};
  const flush = async () => {{
    for (let i = 0; i < 8; i++) await Promise.resolve();
  }};

  let cur = 'web:a';
  let ime = false;
  let failNext = false;
  const pending = [];
  const posts = [];
  const switches = [];
  let composer;
  const palette = new CommandPalette(fakeDoc, makePaletteEls(), {{
    clearComposer: () => composer.clear(),
    slashCommands: () => [
      {{ cmd: '/wish', desc: 'wish', run: () => {{}} }},
      {{ cmd: '/wiki', desc: 'wiki', run: () => {{}} }},
    ],
  }});
  composer = makeComposer(ComposerController, {{
    currentThread: () => cur,
    workspaceApi: () => ({{
      setThread() {{}},
      fileIndex: () => new Promise((resolve) => pending.push({{
        url: '/workspace/index',
        resolve: async (r) => {{ const d = r.__raw ? r.__raw : await r.json(); resolve({{ files: d.files || [] }}); }},
      }})),
    }}),
    threads: () => [
      {{ thread_key: 'web:a', title: 'Alpha 会话', source: 'web' }},
      {{ thread_key: 'web:b', title: 'Beta 会话', source: 'web' }},
    ],
    hideSlash: () => palette.hideSlash(),
    onSlashInput: (val) => palette.updateSlash(val),
    switchAgent: (spec) => {{
      switches.push(spec);
      composer.setSpecialist(spec);
    }},
    api: (url, opt) => new Promise((resolve) => {{
      const entry = {{ url, resolve, aborted: false }};
      opt?.signal?.addEventListener('abort', () => {{ entry.aborted = true; }});
      pending.push(entry);
    }}),
  }});
  palette.els.overlay.classList.add('hidden');
  palette.els.slashMenu.classList.add('hidden');
  composer.mention.menu.classList.add('hidden');
  const input = composer.input;
  input.setSelectionRange = function (s, e) {{
    this.selectionStart = s;
    this.selectionEnd = e;
  }};
  input.focus();
  composer.activateThread(cur);
  composer.setSpecialist('main');
  composer.postMessage = async (tk, body) => {{
    posts.push({{ tk, body }});
    if (failNext) {{
      failNext = false;
      return {{ accepted: false, status: 409, data: {{}} }};
    }}
    return {{
      accepted: true, status: 200,
      data: {{ ok: true, task_id: 't' + posts.length }},
    }};
  }};

  const keydown = (key, opts = {{}}) => {{
    let prevented = false;
    const ev = {{
      key,
      isComposing: ime,
      keyCode: ime ? 229 : 0,
      preventDefault: () => {{ prevented = true; }},
      stopPropagation: () => {{}},
      ...opts,
    }};
    if (composer.mention.handleKey(ev)) return {{ handled: true, prevented }};
    if (palette.handleSlashKey(ev)) return {{ handled: true, prevented }};
    const plainEnter =
      key === 'Enter' && !ev.shiftKey && !ev.isComposing && ev.keyCode !== 229;
    if (plainEnter) {{
      ev.preventDefault();
      void composer.submit(cur, () => true);
      return {{ handled: true, prevented: true, submitted: true }};
    }}
    return {{ handled: false, prevented }};
  }};

  async function step(action) {{
    const obs = {{}};
    if (action === 'TypeAt') {{
      const tag = cur === 'web:a' ? 'only_a' : 'only_b';
      input.value += '@co';
      input.setSelectionRange(input.value.length, input.value.length);
      composer.updateChrome();
      obs.tag = tag;
    }} else if (action === 'TypeSlash') {{
      input.value = '/wi';
      input.setSelectionRange(3, 3);
      composer.updateChrome();
    }} else if (action === 'ImeStart') {{
      ime = true;
      composer.mention.setComposing(true);
      const beforePosts = posts.length;
      const beforePending = pending.length;
      let preventedAny = false;
      for (const k of ['Enter', 'Escape', 'Tab', 'ArrowDown', 'ArrowUp']) {{
        if (composer.mention.handleKey({{
          key: k, isComposing: true, keyCode: 229,
          preventDefault: () => {{ preventedAny = true; }},
        }})) preventedAny = true;
      }}
      const r = keydown('Enter');
      obs.imeClean =
        !preventedAny &&
        !r.submitted &&
        posts.length === beforePosts &&
        pending.length === beforePending;
    }} else if (action === 'ImeEnd') {{
      ime = false;
      composer.mention.setComposing(false);
    }} else if (action === 'Esc') {{
      keydown('Escape');
    }} else if (action === 'Enter') {{
      obs.beforeValue = input.value;
      const r = keydown('Enter');
      obs.enterRes = r;
      await flush();
    }} else if (action === 'SwitchThread') {{
      cur = cur === 'web:a' ? 'web:b' : 'web:a';
      composer.activateThread(cur);
    }} else if (action === 'RespArrive') {{
      advance(200);
      await flush();
      const batch = pending.splice(0, pending.length);
      for (const p of batch) {{
        const isFiles = p.url.includes('/workspace/index');
        p.resolve({{
          ok: true,
          json: async () => (isFiles
            ? {{
              files: [
                {{ ref: 'src/composer.js', name: 'composer.js', dir: 'src' }},
              ],
            }}
            : {{ threads: [] }}),
        }});
      }}
      await flush();
    }} else if (action === 'Send409') {{
      obs.beforeValue = input.value;
      failNext = true;
      await composer.submit(cur, () => true);
      await flush();
    }}
    const mentionVis = !composer.mention.menu.classList.contains('hidden');
    const slashVis = !palette.els.slashMenu.classList.contains('hidden');
    const palVis = palette.isOpen();
    const chips = composer.mention.refBar.children.map(
      (c) => c.dataset.mentionId
    );
    const parsed = parseMentionTokens(input.value).map((t) => t.id);
    obs.inv1 = !(mentionVis && slashVis) && !(mentionVis && palVis);
    obs.inv3 = JSON.stringify(chips) === JSON.stringify(parsed);
    obs.inv4 = !(cur === 'web:b' && input.value.includes('only_a'));
    if (action === 'Esc' || action === 'SwitchThread') {{
      obs.closedAfter = !mentionVis;
    }}
    if (action === 'Send409' && obs.beforeValue.trim()) {{
      const want = obs.beforeValue.trim();
      const failedDraft = composer.drafts.failed.get(cur) || '';
      obs.inv6 = input.value.includes(want) || failedDraft.includes(want);
    }}
    if (action === 'Enter' && !ime && obs.beforeValue.startsWith('@coder')) {{
      const last = posts[posts.length - 1];
      if (last) obs.inv8 = last.body.specialist === 'coder';
    }}
    obs.stateKey = JSON.stringify([
      cur, input.value, mentionVis, slashVis, ime, composer.specialist,
      [...composer.drafts.saved.entries()].sort(),
      [...composer.drafts.failed.entries()].sort(),
      pending.length,
    ]);
    obs.quiescent =
      !mentionVis && !slashVis && !ime && composer.submitting.size === 0;
    return obs;
  }}
  return {{ step }};
}}

const root = await makeWorld().step('ImeEnd');
const seen = new Set([root.stateKey]);
const queue = [[]];
const violations = [];
let transitions = 0;
let quiescentCount = 0;
const MAX_STATES = 900;
const MAX_DEPTH = 5;
while (queue.length && seen.size < MAX_STATES) {{
  const path = queue.shift();
  if (path.length >= MAX_DEPTH) continue;
  for (const action of ACTIONS) {{
    const w = makeWorld();
    let last = null;
    for (const a of [...path, action]) {{
      last = await w.step(a);
    }}
    transitions++;
    for (const [k, v] of Object.entries(last)) {{
      const isInv =
        k.startsWith('inv') || k === 'imeClean' || k === 'closedAfter';
      if (isInv && v === false) {{
        violations.push({{ path: [...path, action], k, last }});
      }}
    }}
    if (last.quiescent) quiescentCount++;
    if (!seen.has(last.stateKey)) {{
      seen.add(last.stateKey);
      queue.push([...path, action]);
    }}
    if (seen.size >= MAX_STATES) break;
  }}
}}
// INV-7: from busy state (menu open + IME), Esc + ImeEnd reaches quiescent
const w2 = makeWorld();
await w2.step('TypeAt');
await w2.step('RespArrive');
await w2.step('ImeStart');
await w2.step('Esc');
await w2.step('ImeEnd');
const endSt = await w2.step('Esc');
process.stdout.write(JSON.stringify({{
  states: seen.size, transitions, quiescentCount,
  inv7: endSt.quiescent,
  violations: violations.slice(0, 5),
}}));
"""
    )
    assert out["violations"] == [], out
    assert out["inv7"] is True, out
    assert out["states"] >= 80, out
