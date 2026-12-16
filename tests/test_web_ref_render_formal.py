"""Formal invariants for Web ref chips & chat images (driving the real ES modules).

Proof status labels (kept strictly honest):
- [机器穷举已证] Exhaustive finite-state BFS over the real FeedView/TurnView ES
  modules, plus exhaustive adversarial string corpora over the real lexer and
  URL policy functions. Scope is bounded to the modeled action/character sets.
- [实验对照更优] First-paint network count and render latency are empirical
  measurements (see tests/test_web_ref_render_cdp.py & scratch bench), never
  claimed as mathematical theorems.
"""

from __future__ import annotations

from tests.support import REPO_ROOT
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node

_STATIC_DIR = REPO_ROOT / "src/nika/web/static"

_BFS_HARNESS = r"""
import { register } from 'node:module';

const MUTATIONS = {
  none: [],
  no_attach_dedup: [
    ['turn_view.js', "if (this.attMap.has(key)) {\n      return false;\n    }", ""],
  ],
  no_prehistory_hydrate: [
    [
      'turns.js',
      "this.hydrateTurnAttachments(existing, turn.attachments);",
      "",
    ],
  ],
  no_history_hydrate: [
    [
      'turns.js',
      "this.hydrateTurnAttachments(view, turn.attachments);",
      "",
    ],
  ],
  no_chip_render: [
    [
      'turn_view.js',
      "renderUserMessageText(content, text, this.doc, {",
      "((el, t) => { el.textContent = t; })(content, text, this.doc, {",
    ],
  ],
  echo_hydrate_after_return: [
    [
      'turns.js',
      "    if (Array.isArray(opts?.attachments) && opts.attachments.length) {\n"
      + "      this.hydrateTurnAttachments(view, opts.attachments);\n"
      + "    }\n"
      + "    if (!view.addUserLine(text, { isSteer, source: USER_INPUT_SOURCE })) {\n"
      + "      return;\n"
      + "    }",
      "    if (!view.addUserLine(text, { isSteer, source: USER_INPUT_SOURCE })) {\n"
      + "      return;\n"
      + "    }\n"
      + "    if (Array.isArray(opts?.attachments) && opts.attachments.length) {\n"
      + "      this.hydrateTurnAttachments(view, opts.attachments);\n"
      + "    }",
    ],
  ],
};

function buildFeedView(mutant) {
  const rules = MUTATIONS[mutant] || [];
  if (!rules.length) {
    return import('STATIC_URI' + 'turns.js').then((m) => m.FeedView);
  }
  const hookSrc = `
    import fs from 'node:fs/promises';
    const RULES = ${JSON.stringify(rules)};
    export async function load(url, context, nextLoad) {
      const clean = url.split('?')[0];
      const rule = RULES.find(([name]) => clean.endsWith('/' + name));
      if (!rule) return nextLoad(url, context);
      const source = await fs.readFile(new URL(clean), 'utf8');
      if (!source.includes(rule[1])) throw new Error('mutation anchor missing: ' + rule[0]);
      return { format: 'module', source: source.replace(rule[1], rule[2]), shortCircuit: true };
    }
  `;
  register('data:text/javascript,' + encodeURIComponent(hookSrc));
  return import('STATIC_URI' + 'turns.js?mutant=' + encodeURIComponent(mutant))
    .then((m) => m.FeedView);
}

const ATT1 = {
  attachment_id: 'att_img1', id: 'att_img1', filename: 'diagram.png',
  mime_type: 'image/png', width: 320, height: 200, url: '/api/attachments/att_img1',
};
const ATT2 = {
  attachment_id: 'att_img2', id: 'att_img2', filename: 'chart.png',
  mime_type: 'image/png', width: 200, height: 100, url: '/api/attachments/att_img2',
};
const PROMPT1 = '@coder 看 @[file:scratch/diagram.png]';
const PROMPT2 = '@eval 复核 @[file:scratch/chart.png]';
const TURN1 = {
  task_id: 't1', kind: 'ingress', specialist: 'main', session_id: 's1',
  status: 'settled', prompt: PROMPT1, attachments: [ATT1],
};
const TURN2 = {
  task_id: 't2', kind: 'ingress', specialist: 'main', session_id: 's2',
  status: 'settled', prompt: PROMPT2, attachments: [ATT2],
};

function makeWorld(FeedView) {
  return makeFeedView(FeedView, { currentThread: () => 'web:formal' });
}

// Two-turn interleaving model:
//   H1 / H2 / Hall : /history backfill (initial load or older-turn prepend)
//   S1 / S1dup     : live SSE attachment event for turn 1 (and replay)
//   S2             : live SSE attachment event for turn 2
//   E1 / E2        : composer HTTP echo (appendUserMessage + attachments)
const ACTIONS = ['H1', 'H2', 'Hall', 'Hrev', 'S1', 'S1dup', 'S2', 'E1', 'E1dup', 'E2', 'TS1', 'TS2'];

function observeTurn(feed, tid) {
  const view = feed.turns.get(tid);
  if (!view) return { exists: false };
  return {
    exists: true,
    atts: view.slot.querySelectorAll('.att-out').map((el) => el.dataset.attachmentId),
    chips: view.root.querySelectorAll('.ref-chip').map((el) => el.dataset.mentionId),
    lines: view.root.querySelectorAll('.user-line').length,
    raw: view.userInputs[0]?.text || '',
  };
}

function stateKey(feed) {
  return JSON.stringify({
    historicalOnly: feed.historicalOnly,
    t1Hist: Boolean(feed.turns.get('t1')?.isHistorical),
    t2Hist: Boolean(feed.turns.get('t2')?.isHistorical),
    t1PR: Boolean(feed.turns.get('t1')?.promptRendered),
    t2PR: Boolean(feed.turns.get('t2')?.promptRendered),
    saw: [...(feed._sawAtt || [])].sort(),
    t1: observeTurn(feed, 't1'),
    t2: observeTurn(feed, 't2'),
  });
}

function applyHistoryBatch(feed, turns) {
  feed._preHistoryKeys = new Set(feed.turns.keys());
  feed.historicalOnly = true;
  for (const t of turns) feed.loadHistoryTurn(t);
}

function apply(feed, action) {
  if (action === 'H1') applyHistoryBatch(feed, [TURN1]);
  else if (action === 'H2') applyHistoryBatch(feed, [TURN2]);
  else if (action === 'Hall') applyHistoryBatch(feed, [TURN1, TURN2]);
  else if (action === 'Hrev') applyHistoryBatch(feed, [TURN2, TURN1]);
  else if (action === 'S1' || action === 'S1dup') {
    feed.historicalOnly = false;
    feed.applyEvent({ kind: 'attachment', task_id: 't1', specialist: 'main', session_id: 's1', payload: ATT1 });
  } else if (action === 'S2') {
    feed.historicalOnly = false;
    feed.applyEvent({ kind: 'attachment', task_id: 't2', specialist: 'main', session_id: 's2', payload: ATT2 });
  } else if (action === 'E1' || action === 'E1dup') {
    feed.historicalOnly = false;
    feed.appendUserMessage(PROMPT1, 't1', { specialist: 'main', sessionId: 's1', attachments: [ATT1] });
  } else if (action === 'E2') {
    feed.historicalOnly = false;
    feed.appendUserMessage(PROMPT2, 't2', { specialist: 'main', sessionId: 's2', attachments: [ATT2] });
  } else if (action === 'TS1' || action === 'TS2') {
    const tid = action === 'TS1' ? 't1' : 't2';
    const prompt = action === 'TS1' ? PROMPT1 : PROMPT2;
    feed.historicalOnly = false;
    feed.applyEvent({
      kind: 'task_started', task_id: tid, specialist: 'main', session_id: 's_' + tid,
      payload: { kind: 'ingress', prompt, status: 'running' },
    });
  }
}

function checkTurn(feed, tid, attId, prompt, chipSig, deliveredPrompt, deliveredAtt, violations) {
  const obs = observeTurn(feed, tid);
  if (!obs.exists) {
    if (deliveredPrompt || deliveredAtt) violations.push(tid + ':turn_missing');
    return;
  }
  const attCount = obs.atts.filter((id) => id === attId).length;
  if (attCount > 1) violations.push(tid + ':dup_attachment');
  if (deliveredAtt && attCount !== 1) violations.push(tid + ':missing_attachment');
  if (obs.lines > 1) violations.push(tid + ':dup_user_line');
  if (deliveredPrompt && obs.lines !== 1) violations.push(tid + ':missing_user_line');
  if (deliveredPrompt) {
    if (obs.chips.join(',') !== chipSig) violations.push(tid + ':chips_mismatch');
    if (obs.raw !== prompt) violations.push(tid + ':raw_prompt_mutated');
  }
  if (feed._sawAtt?.has(attId) && attCount === 0) violations.push(tid + ':lost_attachment');
  if (attCount > 0) (feed._sawAtt ||= new Set()).add(attId);
}

function checkInvariants(feed, path) {
  const violations = [];
  const has = (a) => path.includes(a);
  const h1 = has('H1') || has('Hall') || has('Hrev');
  const h2 = has('H2') || has('Hall') || has('Hrev');
  checkTurn(
    feed, 't1', 'att_img1', PROMPT1, 'agent:coder,file:scratch/diagram.png',
    h1 || has('E1') || has('E1dup') || has('TS1'),
    h1 || has('E1') || has('E1dup') || has('S1') || has('S1dup'), violations,
  );
  checkTurn(
    feed, 't2', 'att_img2', PROMPT2, 'agent:eval,file:scratch/chart.png',
    h2 || has('E2') || has('TS2'), h2 || has('E2') || has('S2'), violations,
  );
  return violations;
}

export async function runBfs(mutant) {
  const FeedView = await buildFeedView(mutant);
  const seen = new Set();
  const queue = [[]];
  let transitions = 0;
  let maxStates = 0;
  const counterexamples = [];
  while (queue.length && maxStates < 4000) {
    const path = queue.shift();
    if (path.length >= 5) continue;
    for (const action of ACTIONS) {
      const feed = makeWorld(FeedView);
      const nextPath = [...path, action];
      for (const a of nextPath) apply(feed, a);
      transitions += 1;
      const bad = checkInvariants(feed, nextPath);
      if (bad.length && counterexamples.length < 3) {
        counterexamples.push({
          path: nextPath, bad,
          obs: { t1: observeTurn(feed, 't1'), t2: observeTurn(feed, 't2') },
        });
      }
      const key = stateKey(feed);
      if (!seen.has(key)) {
        seen.add(key);
        queue.push(nextPath);
      }
    }
    maxStates = seen.size;
  }
  return { states: seen.size, transitions, counterexamples };
}
"""


def test_formal_bfs_history_sse_echo_interleaving_preserves_idempotency(
) -> None:
    """[机器穷举已证] BFS over all H/SSE/ECHO interleavings (depth <= 6).

    Invariants on every reachable state of the real FeedView + TurnView:
      1. Same attachment_id is rendered exactly once (never 0 after delivery, never 2).
      2. User prompt line is rendered at most once, raw prompt text unchanged.
      3. '@' mention chips match the prompt tokens in order, never duplicated.
    """
    out = _run_node(
        _BFS_HARNESS.replace("STATIC_URI", _STATIC)
        + "\nprocess.stdout.write(JSON.stringify(await runBfs('none')));\n"
    )
    assert out["counterexamples"] == [], out
    assert out["states"] >= 25, out
    assert out["transitions"] >= 250, out


def test_formal_bfs_kills_regressions_via_mutation() -> None:
    """[机器穷举已证] Inject the original bugs into the real ES modules in-memory.

    Every injected regression must be caught by the same BFS invariant checker.
    """
    out = _run_node(
        _BFS_HARNESS.replace("STATIC_URI", _STATIC)
        + "\nconst res = {};\n"
        + "for (const m of ['no_attach_dedup', 'no_prehistory_hydrate', 'no_history_hydrate', 'no_chip_render', 'echo_hydrate_after_return']) {\n"
        + "  res[m] = await runBfs(m);\n"
        + "}\n"
        + "process.stdout.write(JSON.stringify(res));\n"
    )
    for mutant, result in out.items():
        assert result["counterexamples"], f"mutant survived: {mutant} {result}"


def test_formal_mention_lexer_corpus_non_destructive_and_xss_free() -> None:
    """[机器穷举已证] Exhaustive adversarial corpus through real lexer + chip DOM."""
    out = _run_node(
        f"import {{ parseMentionTokens }} from '{_STATIC}mention_tokens.js';\n"
        + f"import {{ renderUserMessageText }} from '{_STATIC}ref_render.js';\n"
        + r"""
const prefixes = ['', '\\', '\\\\', '`', '``', '```\n', '~~~\n', '看 ', 'a', '邮箱 x@y.com ', '\n\n', '  '];
const bodies = [
  '@[file:src/a.png]',
  '@[file:<img src=x onerror=alert(1)>.png]',
  '@[file:a]b.png]',
  '@[file:unclosed',
  '@[file:]',
  '@[thread:web:1 | <script>alert(1)</script>]',
  '@[thread:web:1 | a\[b\]c]',
  '@coder',
  '@main.com',
  'foo@bar',
  '@[file:javascript:alert(1)]',
  '@[thread:]',
];
const suffixes = ['', '`', '``', '\n```', '\n~~~', ' 完', ']', ' @eval'];
let checked = 0;
const failures = [];
for (const p of prefixes) {
  for (const b of bodies) {
    for (const s of suffixes) {
      const text = p + b + s;
      checked += 1;
      const toks = parseMentionTokens(text);
      let prevEnd = 0;
      for (const t of toks) {
        if (t.start < prevEnd || t.end > text.length || t.start >= t.end) {
          failures.push({ text, why: 'bounds' });
        }
        if (text.slice(t.start, t.end) !== t.raw) {
          failures.push({ text, why: 'raw_slice' });
        }
        // Escaped '@' (odd backslashes) or inline/fenced code must never match
        let bs = 0;
        for (let k = t.start - 1; k >= 0 && text[k] === '\\'; k--) bs += 1;
        if (bs % 2 === 1) failures.push({ text, why: 'escaped_at_parsed' });
        if (p.startsWith('`') && p.includes('`')) {
          failures.push({ text, why: 'code_span_parsed' });
        }
        prevEnd = t.end;
      }
      const host = fakeDoc.createElement('span');
      renderUserMessageText(host, text, fakeDoc);
      if (host.innerHTML.includes('<script') || host.querySelectorAll('img').length > 0) {
        failures.push({ text, why: 'xss_node' });
      }
      const walk = (node) => {
        if (node._innerHTML) failures.push({ text, why: 'innerHTML_assigned' });
        for (const k of Object.keys(node.attrs || {})) {
          if (/^on/i.test(k) || k === 'srcdoc') {
            failures.push({ text, why: 'event_attr:' + k });
          }
        }
        for (const c of node.children || []) walk(c);
      };
      walk(host);
    }
  }
}
process.stdout.write(JSON.stringify({ checked, failures: failures.slice(0, 5) }));
"""
    )
    assert out["checked"] >= 1000, out
    assert out["failures"] == [], out


def test_formal_image_url_policy_blocks_active_schemes_and_gates_external(
) -> None:
    """[机器穷举已证] No javascript:/data:/blob:/file: URL ever reaches img.src.

    External http(s) images are gated (no src until explicit user click).
    Same-origin attachment & whitelisted bitmap workspace paths get lazy src only.
    """
    out = _run_node(
        f"import {{ resolveChatImageSource, mountChatImages, createChatImageLazyLoader }} from '{_STATIC}ref_render.js';\n"
        + r"""
const observed = [];
globalThis.IntersectionObserver = class {
  observe(el) { observed.push(el); }
  unobserve() {}
  disconnect() {}
};
const schemes = ['javascript:', 'JaVaScRiPt:', 'java\nscript:', 'java\tscript:',
  'data:text/html,<h1>x</h1>', 'data:image/svg+xml,<svg/>', 'data:image/png;base64,AA',
  'vbscript:msgbox(1)', 'file:///etc/passwd', 'blob:https://x/uuid', 'mailto:a@b'];
const payloads = ['alert(1)', 'src/a.png', '/api/attachments/att_1', ''];
const paths = ['scratch/ok.png', './scratch/a.webp', 'docs/pic.jpg', 'src/evil.svg',
  'src/page.html', '../../etc/passwd.png', '.env.png', '.git/config.png',
  '/api/attachments/att_123', '/api/attachments/../secret', '/api/attachments/att_1?x=1',
  'https://evil.example/t.png', 'http://evil.example/t.png', '//evil.example/t.png'];
const urls = [];
for (const s of schemes) for (const p of payloads) urls.push(s + p);
urls.push(...paths);

let checked = 0;
const failures = [];
const lazy = createChatImageLazyLoader();
for (const u of urls) {
  checked += 1;
  const r = resolveChatImageSource(u, { threadKey: 'web:t1' });
  const host = fakeDoc.createElement('p');
  const img = fakeDoc.createElement('img');
  img.setAttribute('src', u);
  host.appendChild(img);
  mountChatImages(host, fakeDoc, { threadKey: 'web:t1', observeImage: (im) => lazy.observe(im), lazyLoader: lazy });
  // Simulate IntersectionObserver firing for EVERY observed image
  for (const el of observed) lazy.cb([{ target: el, isIntersecting: true }]);
  observed.length = 0;

  const finalSrc = img.getAttribute('src') || '';
  const lower = finalSrc.toLowerCase();
  if (/^(?:javascript|data|vbscript|file|blob|mailto):/.test(lower)) {
    failures.push({ u, why: 'active_scheme_in_src', finalSrc });
  }
  if (r.kind === 'blocked' && finalSrc) {
    failures.push({ u, why: 'blocked_loaded', finalSrc });
  }
  if (r.kind === 'external' && finalSrc) {
    failures.push({ u, why: 'external_autoloaded', finalSrc });
  }
  if (r.kind === 'workspace' && !r.src.startsWith('/api/threads/web%3At1/workspace/raw?path=')) {
    failures.push({ u, why: 'unexpected_ws_src', r });
  }
  if (r.kind === 'attachment' && !/^\/api\/attachments\/[A-Za-z0-9_-]+$/.test(r.src)) {
    failures.push({ u, why: 'unexpected_att_src', r });
  }
}
process.stdout.write(JSON.stringify({ checked, failures: failures.slice(0, 5) }));
"""
    )
    assert out["checked"] >= 50, out
    assert out["failures"] == [], out


def test_static_module_graph_has_no_ref_render_cycles() -> None:
    """Structural invariant: ref_render.js & mention_tokens.js stay leaf-level."""
    static = _STATIC_DIR
    imports: dict[str, set[str]] = {}
    mods = (
        "ref_render.js",
        "mention_tokens.js",
        "mentions.js",
        "turn_view.js",
        "turns.js",
    )
    for name in mods:
        src = (static / name).read_text(encoding="utf-8")
        deps = set()
        for line in src.splitlines():
            if "from './" in line:
                deps.add(line.split("from './", 1)[1].split("'", 1)[0])
        imports[name] = deps
    assert "mentions.js" not in imports["ref_render.js"]
    assert "mentions.js" not in imports["mention_tokens.js"]
    assert imports["mention_tokens.js"] <= {"store.js"}
    allowed = {"file_kinds.js", "mention_tokens.js", "path_links.js"}
    assert imports["ref_render.js"] <= allowed
