"""Property-based GUI suite derived from every historical Web UI bug-fix commit.

Covers all ~50 GUI hardening commits from cffc4ca and feat/terminal-gui-markdown
plus task-card session isolation, exercising randomized + adversarial inputs
against the real bundled ES modules in Node (deterministically seeded).
"""

from __future__ import annotations

import json
import random
import string

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def _rand_text(rng: random.Random, alphabet: str, lo: int, hi: int) -> str:
    return "".join(rng.choice(alphabet) for _ in range(rng.randint(lo, hi)))


def test_prop_stream_random_chunk_splits_match_batch_render_exactly() -> None:
    """Commits e826eb0..fcbceb4 + Phase 1 frontier: arbitrary chunking is lossless."""
    rng = random.Random(7001)
    fragments = [
        "## Heading Alpha\n\n",
        "Paragraph with **bold**, *em*, `code`, and [ref] link.\n\n",
        "```python\ndef f(x):\n    return x + 1\n```\n\n",
        "````markdown\nnested ```js\nlet a = 1;\n```\n````\n\n",
        "> quote line\n> - quoted item\n>   ```js\n>   q();\n>   ```\n\n",
        "- item one\n  - nested\n- item two\n\n- loose item\n\n",
        "1. first\n2. second\n\n1. sibling ordered\n\n",
        "| Col A | Col B |\n| --- | --- |\n| a\\|b | `x|y` |\n\n",
        "<details>\n<summary>More</summary>\n\ninside **md**\n\n</details>\n\n",
        "<div class=\"note\">\n\n<div>\n\ndeep\n\n</div>\n\n</div>\n\n",
        " trailing partial `",
        "~~~\ntilde ``` fence\n~~~\r\n\r\n",
        "[ref]: https://example.com \"Title\"\n",
    ]
    docs: list[str] = []
    for _ in range(24):
        count = rng.randint(3, 10)
        docs.append("".join(rng.choice(fragments) for _ in range(count)))
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "let seed = 99;\n"
        "const rand = (n) => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed % n; };\n"
        f"const docs = {json.dumps(docs)};\n"
        "const mismatches = [];\n"
        "let nonIdempotent = 0;\n"
        "for (let d = 0; d < docs.length; d++) {\n"
        "  const full = docs[d];\n"
        "  const host = new FakeEl();\n"
        "  const render = renderMarkdown;\n"
        "  const view = new MarkdownStreamView(fakeDoc, host, { render });\n"
        "  let pos = 0;\n"
        "  while (pos < full.length) {\n"
        "    pos = Math.min(full.length, pos + 1 + rand(19));\n"
        "    const prefix = full.slice(0, pos);\n"
        "    view.update(prefix, true);\n"
        "    const s1 = smoothStreamingText(prefix);\n"
        "    if (smoothStreamingText(s1) !== s1) { nonIdempotent++; }\n"
        "  }\n"
        "  view.finish(full);\n"
        "  const got = host.children.map((c) => c.innerHTML).join('');\n"
        "  const want = render.blocks(full).map((b) => b.html).join('');\n"
        "  if (got !== want) { mismatches.push({ d, got: got.slice(0, 160), want: want.slice(0, 160) }); }\n"
        "}\n"
        "process.stdout.write(JSON.stringify({ mismatches, nonIdempotent }));"
    )
    assert out["nonIdempotent"] == 0
    assert out["mismatches"] == []


def test_prop_sanitizer_neutralizes_adversarial_css_and_html() -> None:
    """Commits 9a88ac6..dbfaa6b: arbitrary CSS/HTML never hijacks layout or executes."""
    rng = random.Random(7002)
    attacks = [
        "position:fixed;inset:0",
        "position: absolute; top:0;left:0;width:100vw;height:100vh",
        "background:url(https://evil.example/x)",
        "background:image-set('https://evil.example/x' 1x)",
        "width:calc(100% - -10px)",
        "margin:var(--evil)",
        "content:\"position:fixed\"",
        "color:red;/*x*/position:fixed",
        "top:-1px",
        "z-index:99999",
    ]
    styles = []
    for _ in range(60):
        noise = _rand_text(rng, string.ascii_letters + " :;-%()\"'", 0, 12)
        styles.append(rng.choice(attacks) + noise)
    out = _run_node(
        f"import {{ guardAttribute, isSafeUrl, SANITIZE_CONFIG }} from '{_STATIC}sanitize.js';\n"
        f"const styles = {json.dumps(styles)};\n"
        "const leaks = [];\n"
        "for (const raw of styles) {\n"
        "  const data = { attrName: 'style', attrValue: raw, keepAttr: true };\n"
        "  guardAttribute(null, data);\n"
        "  const clean = data.keepAttr ? data.attrValue : '';\n"
        "  const low = String(clean || '').toLowerCase();\n"
        "  const stripped = low.replace(/\"[^\"]*\"|'[^']*'/g, '');\n"
        "  for (const bad of ['position:', 'fixed', 'absolute', 'url(', 'image-set(', 'z-index', 'var(']) {\n"
        "    if (stripped.includes(bad)) { leaks.push({ raw, clean, bad }); }\n"
        "  }\n"
        "  const idData = { attrName: 'id', attrValue: 'appView', keepAttr: true };\n"
        "  guardAttribute(null, idData);\n"
        "  if (idData.keepAttr) { leaks.push({ raw, idClean: idData.attrValue }); }\n"
        "}\n"
        "const urls = ['javascript:alert(1)', 'data:text/html,<script>1</script>', 'vbscript:x', '  java\\nscript:1'];\n"
        "const badUrls = urls.filter((u) => isSafeUrl(u));\n"
        "process.stdout.write(JSON.stringify({ leaks, badUrls }));"
    )
    assert out["badUrls"] == []
    assert out["leaks"] == []


def test_prop_drafts_isolated_across_switches_and_failures() -> None:
    """Commits 0388764..fcbceb4: no draft loss or cross-thread leakage."""
    out = _run_node(
        f"import {{ ComposerDrafts }} from '{_STATIC}drafts.js';\n"
        "let seed = 7;\n"
        "const rand = (n) => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed % n; };\n"
        "const d = new ComposerDrafts();\n"
        "const threads = ['web:a', 'web:b', 'web:c'];\n"
        "const model = { 'web:a': '', 'web:b': '', 'web:c': '' };\n"
        "let cur = 'web:a';\n"
        "let input = d.switchTo(cur, '');\n"
        "let violations = 0;\n"
        "for (let step = 0; step < 400; step++) {\n"
        "  const op = rand(4);\n"
        "  if (op === 0) {\n"
        "    input += String.fromCharCode(97 + rand(26));\n"
        "    model[cur] = input;\n"
        "  } else if (op === 1) {\n"
        "    const next = threads[rand(threads.length)];\n"
        "    input = d.switchTo(next, input);\n"
        "    cur = next;\n"
        "    if (input !== model[cur]) { violations++; }\n"
        "  } else if (op === 2 && input) {\n"
        "    const failedText = input;\n"
        "    input = '';\n"
        "    model[cur] = '';\n"
        "    const restored = d.recordFailure({ threadKey: cur, text: failedText, isActive: true, currentValue: input });\n"
        "    input = restored;\n"
        "    model[cur] = restored;\n"
        "  } else if (op === 3) {\n"
        "    input = '';\n"
        "    model[cur] = '';\n"
        "  }\n"
        "}\n"
        "process.stdout.write(JSON.stringify({ violations }));"
    )
    assert out["violations"] == 0


def test_prop_slash_router_preserves_typos_and_sends_absolute_paths() -> None:
    """Commits 5c31e7f + de9a3c7: typos keep drafts; POSIX paths never eaten."""
    rng = random.Random(7004)
    typos = [
        "/" + _rand_text(rng, string.ascii_lowercase, 1, 9) for _ in range(80)
    ]
    typos = [t for t in typos if t not in ("/new", "/theme", "/agent", "/ws")]
    paths = [
        "/Users/dev/notes.md",
        "/etc/hosts",
        "/var/log/system.log",
        "/",
        "/tmp/a b/c.txt",
    ]
    out = _run_node(
        f"import {{ SlashCommandRouter }} from '{_STATIC}slash_commands.js';\n"
        f"const typos = {json.dumps(typos)};\n"
        f"const paths = {json.dumps(paths)};\n"
        "const router = new SlashCommandRouter(\n"
        "  { setSpecialist() {}, focusWorkspace() {}, setWorkspace() {} },\n"
        "  { slashCommands: () => [{ cmd: '/new', run() {} }], notify() {},\n"
        "    openPalette() {}, applyTheme() {}, isMobile: () => false },\n"
        ");\n"
        "const badTypos = typos.filter((t) => router.execute(t) !== 'unknown');\n"
        "const eatenPaths = paths.filter((p) => router.execute(p) !== false);\n"
        "const commands = [\n"
        "  '/new', '/theme amber', '/theme', '/agent coder', '/ws repo', '/ws',\n"
        "];\n"
        "const badCmds = commands.filter((c) => router.execute(c) !== 'handled');\n"
        "process.stdout.write(JSON.stringify({ badTypos, eatenPaths, badCmds }));"
    )
    assert out["badTypos"] == []
    assert out["eatenPaths"] == []
    assert out["badCmds"] == []


def test_prop_feed_multi_session_interleavings_keep_state_consistent() -> None:
    """Task-card sessions: approval queue persists across focus; steers dedupe."""
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "let seed = 42;\n"
        "const rand = (n) => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed % n; };\n"
        "let activeSession = 's_main';\n"
        "let currentApproval = null;\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  activeSession: () => activeSession,\n"
        "  onApproval: (a) => { currentApproval = a; },\n"
        "});\n"
        "const sessions = [\n"
        "  { sid: 's_main', spec: 'main', tid: 't_main' },\n"
        "  { sid: 's_coder', spec: 'coder', tid: 't_coder' },\n"
        "];\n"
        "let violations = 0;\n"
        "let seq = 0;\n"
        "for (let i = 0; i < 300; i++) {\n"
        "  const s = sessions[rand(2)];\n"
        "  const op = rand(7);\n"
        "  const base = { task_id: s.tid, session_id: s.sid, specialist: s.spec, seq: ++seq };\n"
        "  if (op === 0) {\n"
        "    feed.appendUserMessage('steer-' + i, s.tid, { isSteer: true, sessionId: s.sid });\n"
        "    feed.applyEvent({ ...base, kind: 'state_sync', payload: { state: 'steered', text: 'steer-' + i } });\n"
        "  } else if (op === 1) {\n"
        "    feed.applyEvent({ ...base, kind: 'text_delta', payload: { delta: 'chunk ' + i + ' ' } });\n"
        "  } else if (op === 2) {\n"
        "    feed.applyEvent({ ...base, kind: 'need_decision', payload: { approval_id: 'ap-' + i, text: 'ok?' } });\n"
        "  } else if (op === 3) {\n"
        "    feed.applyEvent({ ...base, kind: 'final', payload: { text: 'done ' + i } });\n"
        "  } else if (op === 4) {\n"
        "    feed.applyEvent({ ...base, kind: 'error', payload: { error: 'boom' } });\n"
        "  } else if (op === 5) {\n"
        "    activeSession = activeSession === 's_main' ? 's_coder' : 's_main';\n"
        "    feed.applyFilter();\n"
        "  } else {\n"
        "    feed.applyEvent({ ...base, kind: 'step', payload: { step: 1, status: 'running' } });\n"
        "  }\n"
        "  const pendingItems = feed.decisionState.items;\n"
        "  if (Boolean(currentApproval) !== (pendingItems.length > 0)) { violations++; }\n"
        "  if (currentApproval && !pendingItems.some((it) => it.id === currentApproval.id)) { violations++; }\n"
        "  for (const v of feed.turns.values()) {\n"
        "    const shouldHide = Boolean(activeSession && v.sessionId && v.sessionId !== activeSession);\n"
        "    if (v.root.classList.contains('hidden') !== shouldHide) { violations++; }\n"
        "    const texts = v.root.querySelectorAll('.user-line').map(\n"
        "      (el) => el.children[1]?.textContent ?? el.textContent);\n"
        "    if (new Set(texts).size !== texts.length) { violations++; }\n"
        "  }\n"
        "}\n"
        "process.stdout.write(JSON.stringify({ violations }));"
    )
    assert out["violations"] == 0


def test_prop_math_stream_splits_currency_and_code_safety() -> None:
    """Random chunking of mixed math/currency/code prose must match batch HTML
    byte-for-byte and never promote currency or code dollars into math."""
    rng = random.Random(7401)
    fragments = [
        "行内 $E=mc^2$ 与 \\(a_i + b_j\\) 公式。",
        "价格 $100 和 $200，折扣 $5 或 $99.95。",
        "代码 `$x$` 与 `$$y$$`，转义 \\$300 和 \\$z\\$。",
        "**强调 $a_i + b_j$ 混排** 与 *斜体 $c*d$ 测试*。",
        "$$\nx = 1\n\ny = 2\n$$\n\n",
        "\\[\n\\sum_{i=1}^n i\n\\]\n\n",
        "```bash\necho $HOME $USER\n```\n\n",
        "- **理论最快**：首屏与 $N$ 无关（$\\Theta(\\log N + V)$）\n",
        "未闭合 $u + v 与 \\(w 保留字面，",
        "下一行 $z_0$ 正常闭合。\n\n",
        "> 引用内 $q_1$\n>\n> $$\n> q = 2\n> $$\n\n",
        "- 列表项 $l_1$\n\n  $$\n  l = 2\n  $$\n\n",
    ]
    docs = [
        "".join(rng.choice(fragments) for _ in range(rng.randint(2, 6)))
        for _ in range(30)
    ]
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        "let seed = 7401;\n"
        "const rand = (n) => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed % n; };\n"
        f"const docs = {json.dumps(docs)};\n"
        "const mismatches = [];\n"
        "const currencyLeaks = [];\n"
        "let streamErrors = 0;\n"
        "for (let d = 0; d < docs.length; d++) {\n"
        "  const full = docs[d];\n"
        "  const host = new FakeEl('div');\n"
        "  const view = new MarkdownStreamView(fakeDoc, host);\n"
        "  let pos = 0;\n"
        "  while (pos < full.length) {\n"
        "    pos = Math.min(full.length, pos + 1 + rand(17));\n"
        "    try { view.update(full.slice(0, pos), true); } catch { streamErrors++; }\n"
        "  }\n"
        "  view.finish(full);\n"
        "  const got = host.children.map((c) => c.innerHTML).join('');\n"
        "  const want = renderMarkdown(full);\n"
        "  if (got !== want) { mismatches.push({ d, got, want }); }\n"
        "  for (const m of got.matchAll(/<span data-md-math=\"[^\"]*\">([\\s\\S]*?)<\\/span>/g)) {\n"
        "    if (/^\\$\\d/.test(m[1]) || m[1].includes('$HOME') || m[1].includes('300')) {\n"
        "      currencyLeaks.push({ d, seg: m[1] });\n"
        "    }\n"
        "  }\n"
        "  view.dispose();\n"
        "}\n"
        "process.stdout.write(JSON.stringify({ mismatches, currencyLeaks, streamErrors }));"
    )
    assert out["streamErrors"] == 0
    assert out["currencyLeaks"] == []
    assert out["mismatches"] == []
