"""Regression suite for findings from the final independent GUI review."""

from __future__ import annotations

from tests.support import REPO_ROOT
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_stream_resolves_reference_links_before_and_after_frontier() -> None:
    """Critical 1: streamed finish() must resolve forward/backward ref links with titles."""
    out = _run_node(
        f"import {{ createMarkdownRenderer }} from '{_STATIC}markdown.js';\n"
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        "const render = createMarkdownRenderer({ sanitize: (h) => h });\n"
        "const cases = [\n"
        "  'First para with [ref].\\n\\nSecond para.\\n\\n[ref]: https://example.com \"Title\"\\n',\n"
        "  '[ref]: https://a.com \"First\"\\n[ref]: https://b.com \"Second\"\\n\\nUse [ref] here.\\n\\nTail.',\n"
        "  '```md\\n[ref]: https://evil.example\\n```\\n\\nUse [ref] plain.\\n\\nEnd.',\n"
        "];\n"
        "const results = [];\n"
        "for (const full of cases) {\n"
        "  const host = new FakeEl();\n"
        "  const view = new MarkdownStreamView(fakeDoc, host, { render });\n"
        "  for (let i = 0; i < full.length; i += 11) {\n"
        "    view.update(full.slice(0, i + 11), true);\n"
        "  }\n"
        "  view.finish(full);\n"
        "  const got = host.children.map((c) => c.innerHTML).join('');\n"
        "  const want = render.blocks(full).map((b) => b.html).join('');\n"
        "  results.push({ equal: got === want, got, want });\n"
        "}\n"
        "process.stdout.write(JSON.stringify(results));"
    )
    for r in out:
        assert r["equal"], f"got={r['got']!r} want={r['want']!r}"
    assert 'title="Title"' in out[0]["got"]
    assert 'href="https://a.com"' in out[1]["got"]
    assert "https://b.com" not in out[1]["got"]
    assert 'href="https://evil.example"' not in out[2]["got"]


def test_streaming_tail_link_def_does_not_churn_settled_dom() -> None:
    """Critical 1b: streaming a citation URL must not replace unrelated settled paragraphs."""
    out = _run_node(
        f"import {{ createMarkdownRenderer }} from '{_STATIC}markdown.js';\n"
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        "const render = createMarkdownRenderer({ sanitize: (h) => h });\n"
        "const host = new FakeEl();\n"
        "const view = new MarkdownStreamView(fakeDoc, host, { render });\n"
        "const base = 'Plain paragraph one without brackets.\\n\\nSee [cite] here.\\n\\n';\n"
        "view.update(base, true);\n"
        "const plainEl = host.children[0];\n"
        "for (const tail of ['[cite]: https://exa', '[cite]: https://example.co', '[cite]: https://example.com']) {\n"
        "  view.update(base + tail, true);\n"
        "}\n"
        "process.stdout.write(JSON.stringify({ plainKept: host.children[0] === plainEl }));"
    )
    assert out["plainKept"] is True


def test_frontier_does_not_split_multiline_html_comments_or_raw_tags() -> None:
    """Important 1: blank lines inside <!-- --> or <script>/<style> never settle early."""
    out = _run_node(
        f"import {{ createMarkdownRenderer }} from '{_STATIC}markdown.js';\n"
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        "const render = createMarkdownRenderer({ sanitize: (h) => h });\n"
        "const cases = [\n"
        "  '<!--\\n\\ninternal **note**\\n\\n-->\\n\\nAfter **bold**.',\n"
        "  '<style>\\n.a { color: red; }\\n\\n.b { color: blue; }\\n</style>\\n\\nAfter.',\n"
        "];\n"
        "const results = [];\n"
        "for (const full of cases) {\n"
        "  const host = new FakeEl();\n"
        "  const view = new MarkdownStreamView(fakeDoc, host, { render });\n"
        "  for (let i = 0; i < full.length; i += 7) {\n"
        "    view.update(full.slice(0, i + 7), true);\n"
        "  }\n"
        "  view.finish(full);\n"
        "  const got = host.children.map((c) => c.innerHTML).join('');\n"
        "  const want = render.blocks(full).map((b) => b.html).join('');\n"
        "  results.push({ equal: got === want, got, want });\n"
        "}\n"
        "process.stdout.write(JSON.stringify(results));"
    )
    for r in out:
        assert r["equal"], f"got={r['got']!r} want={r['want']!r}"


def test_approve_resume_uses_real_backend_new_task_sequence() -> None:
    """Critical 2: backend closes old task and runs RESUME_DECISION under a new task_id."""
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ ThreadActions }} from '{_STATIC}thread_actions.js';\n"
        "const running = [];\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r, l) => running.push(r ? 'run:' + l : 'idle'),\n"
        "});\n"
        "const actions = new ThreadActions(fakeDoc, {\n"
        "  feed, currentThread: () => 'web:a', session: { generation: 1 },\n"
        "  api: async () => {\n"
        "    feed.applyEvent({\n"
        "      kind: 'state_sync', task_id: 'task_old', session_id: 's1', specialist: 'main',\n"
        "      seq: 2, payload: { state: 'decided', decision: 'approve', approval_id: 'task_old' },\n"
        "    });\n"
        "    feed.applyEvent({\n"
        "      kind: 'text_delta', task_id: 'task_new', session_id: 's1', specialist: 'main',\n"
        "      seq: 3, payload: { delta: 'Pushed **ok**.' },\n"
        "    });\n"
        "    feed.applyEvent({\n"
        "      kind: 'final', task_id: 'task_new', session_id: 's1', specialist: 'main',\n"
        "      seq: 4, payload: { text: 'Pushed **ok**.' },\n"
        "    });\n"
        "    return { ok: true, json: async () => ({ ok: true, task_id: 'task_new' }) };\n"
        "  },\n"
        "  notify() {},\n"
        "});\n"
        "feed.appendUserMessage('push please', 'task_old', { sessionId: 's1' });\n"
        "feed.applyEvent({\n"
        "  kind: 'need_decision', task_id: 'task_old', session_id: 's1', specialist: 'main',\n"
        "  seq: 1, payload: { approval_id: 'task_old', text: 'Push to origin?' },\n"
        "});\n"
        "await actions.decide('approve');\n"
        "const view = feed.turns.get('task_old');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  activeTasks: [...feed.activeTasks],\n"
        "  lastRunning: running[running.length - 1],\n"
        "  sameTurn: feed.turns.get('task_new') === view,\n"
        "  turnCount: new Set(feed.turns.values()).size,\n"
        "  userLines: view.root.querySelectorAll('.user-line').length,\n"
        "  stepLabel: view.steps.toggle.textContent,\n"
        "  body: view.body.innerHTML,\n"
        "}));"
    )
    assert out["activeTasks"] == []
    assert out["lastRunning"] == "idle"
    assert out["sameTurn"] is True
    assert out["turnCount"] == 1
    assert out["userLines"] == 1
    assert "waiting" not in out["stepLabel"]
    assert "Push to origin?" in out["body"]
    assert "<strong>ok</strong>" in out["body"]


def test_hidden_session_approval_survives_other_session_events() -> None:
    """Critical 3: finishing/steering one session must not erase another's approval."""
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "let activeSession = 's_main';\n"
        "const feed = makeFeedView(FeedView, { activeSession: () => activeSession });\n"
        "feed.applyEvent({\n"
        "  kind: 'need_decision', task_id: 'tc', session_id: 's_coder', specialist: 'coder',\n"
        "  seq: 1, payload: { approval_id: 'ap_c', text: 'coder push?' },\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'need_decision', task_id: 'tm', session_id: 's_main', specialist: 'main',\n"
        "  seq: 2, payload: { approval_id: 'ap_m', text: 'main write?' },\n"
        "});\n"
        "feed.appendUserMessage('busy work', 'tc_run', { sessionId: 's_coder' });\n"
        "feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: 'tc_run', session_id: 's_coder', specialist: 'coder',\n"
        "  seq: 3, payload: { state: 'steered', text: 'hold on' },\n"
        "});\n"
        "const mainKeptAfterHiddenSteer = feed.approvalId;\n"
        "feed.applyEvent({\n"
        "  kind: 'final', task_id: 'tm2', session_id: 's_main', specialist: 'main',\n"
        "  seq: 4, payload: { text: 'main done' },\n"
        "});\n"
        "const pendingWhileMain = feed.pendingApprovalIds();\n"
        "activeSession = 's_coder';\n"
        "feed.applyFilter();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  mainKeptAfterHiddenSteer, coderApproval: feed.approvalId, pendingWhileMain,\n"
        "}));"
    )
    assert out["mainKeptAfterHiddenSteer"] == "ap_c"
    assert out["coderApproval"] == "ap_c"
    assert out["pendingWhileMain"] == ["tc", "tm"]


def test_reload_waiting_approval_shows_stop_from_initial_hidden_dom() -> None:
    """Important 2: #stopBtn starts hidden in index.html and must unhide after replay."""
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        "fakeDoc.getElementById('stopBtn').classList.add('hidden');\n"
        "const feed = makeFeedView(FeedView);\n"
        "const model = {\n"
        "  byKey: new Map([['web:t', { active_task_id: 't1', last_specialist: 'main' }]]),\n"
        "  select() {}, titleFor: () => 't',\n"
        "};\n"
        "const nav = new ThreadNavigator('web:t', {\n"
        "  doc: fakeDoc, model, feed, sidebar: { renderContainer() {} },\n"
        "});\n"
        "feed.hooks.onRunning = (r, l) => nav.syncRunningUi(r, l);\n"
        "feed.applyHistory(\n"
        "  [{ task_id: 't1', specialist: 'main', status: 'need_decision', prompt: 'push?' }],\n"
        "  [{ task_id: 't1', specialist: 'main', kind: 'need_decision', seq: 1, payload: { approval_id: 'a1', text: 'ok?' } }],\n"
        ");\n"
        "process.stdout.write(JSON.stringify({\n"
        "  stopHidden: fakeDoc.getElementById('stopBtn').classList.contains('hidden'),\n"
        "}));"
    )
    assert out["stopHidden"] is False


def test_language_load_refreshes_only_turns_using_that_language() -> None:
    """Important 3: loading rust must not reset an unrelated plain-markdown turn."""
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ loadLanguage }} from '{_STATIC}highlight.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "const plain = feed.ensureTurn('t_plain', 'main');\n"
        "plain.setBodyText('Just **plain** prose without code.');\n"
        "const plainEl = plain.body.children[0];\n"
        "const code = feed.ensureTurn('t_code', 'coder');\n"
        "code.setBodyText('```rust\\nfn main() {}\\n```');\n"
        "await loadLanguage('rust');\n"
        "await Promise.resolve();\n"
        "process.stdout.write(JSON.stringify({ plainKept: plain.body.children[0] === plainEl }));"
    )
    assert out["plainKept"] is True


def test_failed_grammar_import_is_retriable() -> None:
    """Important 3b: transient grammar load failure must not permanently disable language."""
    out = _run_node(
        f"import {{ isLanguageLoaded }} from '{_STATIC}highlight.js';\n"
        "process.stdout.write(JSON.stringify({ goLoaded: isLanguageLoaded('go') }));"
    )
    assert out["goLoaded"] is False
    hl_path = REPO_ROOT / "src/nika/web/static/highlight.js"
    hl = hl_path.read_text(encoding="utf-8")
    catch_block = hl.split(".catch(")[-1]
    assert "loaded.add" not in catch_block, (
        "failed dynamic import() must not mark grammar as permanently loaded"
    )


def test_vendor_immutable_cache_requires_version_fingerprint() -> None:
    """Important 4: immutable cache only when URL carries an explicit ?v= fingerprint."""
    for rel in ("markdown.js", "sanitize.js", "highlight.js"):
        src = (REPO_ROOT / "src/nika/web/static" / rel).read_text(encoding="utf-8")
        assert "./vendor/" in src
        assert "?v=" in src, f"{rel} must fingerprint vendor import URLs"
    web_ui = (REPO_ROOT / "src/nika/web/web_ui.py").read_text(encoding="utf-8")
    assert "query_string" in web_ui


def test_feed_does_not_force_smooth_scroll_on_container() -> None:
    """Important 5: programmatic stream/history scrollTop must stay instant."""
    css = (REPO_ROOT / "src/nika/web/static/styles.css").read_text(encoding="utf-8")
    feed_rule = css.split(".studio-feed {")[1].split("}")[0]
    assert "scroll-behavior: smooth" not in feed_rule


def test_agent_bar_waiting_badge_and_stale_switch_guard() -> None:
    """Important 6: need_decision shows waiting badge; stale switched echo ignored."""
    out = _run_node(
        f"import {{ AgentBar }} from '{_STATIC}agent_bar.js';\n"
        "globalThis.fetch = async () => new Promise(() => {});\n"
        "const host = new FakeEl();\n"
        "const bar = new AgentBar(fakeDoc, host, { onFocus() {} });\n"
        "bar.reset('web:card');\n"
        "bar.load({ focus_specialist: 'main', agents: [{ specialist: 'main', session_id: 's1', status: 'idle' }] });\n"
        "bar.applyEvent({ kind: 'need_decision', specialist: 'coder', session_id: 's2', payload: {} });\n"
        "const coderStatus = bar.agents.get('coder');\n"
        "void bar.switchTo('coder');\n"
        "bar.applyEvent({\n"
        "  kind: 'state_sync', seq: 1, payload: { state: 'switched', specialist: 'main' },\n"
        "});\n"
        "process.stdout.write(JSON.stringify({ coderStatus, focus: bar.focus }));"
    )
    assert out["coderStatus"] == "waiting"
    assert out["focus"] == "coder"
