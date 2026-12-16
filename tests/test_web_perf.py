"""GUI performance contracts: compression, caching, lazy grammars, incremental lexing."""

from __future__ import annotations

from pathlib import Path

import httpx

from nika.contracts import IngressEnvelope, ReplyKind, ReplyTarget
from nika.im.feishu import FeishuAdapter
from nika.runtime.events import OutputEventBus
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import REPO_ROOT
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


class _NoopScheduler:
    pass


async def test_static_assets_use_gzip_and_vendor_long_cache(
    tmp_path: Path,
) -> None:
    ledger = NikaLedger(tmp_path / "perf.db")
    bus = OutputEventBus(ledger)
    auth = SingleUserAuth.from_plaintext("pw")
    try:
        await ledger.accept_ingress(
            IngressEnvelope(
                "ev1",
                "web",
                "web:perf",
                "hi",
                ReplyTarget(ReplyKind.WEB_ONLY),
            )
        )
        await bus.emit(
            thread_key="web:perf",
            task_id="t1",
            session_id="s1",
            specialist="main",
            kind="final",
            payload={"text": "done"},
        )
        app = create_http_app(
            HttpDaemonDeps(
                feishu_adapter=FeishuAdapter(
                    scheduler=_NoopScheduler(),  # type: ignore[arg-type]
                    allowlist=frozenset({"ou_owner"}),
                ),
                auth=auth,
                ledger=ledger,
                event_bus=bus,
            )
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            client.cookies.set(
                "nika_session", auth.login("127.0.0.1", "pw").token
            )
            css = await client.get(
                "/static/styles.css", headers={"Accept-Encoding": "gzip"}
            )
            assert css.status_code == 200
            assert css.headers.get("content-encoding") == "gzip"
            assert "no-cache" in css.headers.get("cache-control", "")

            unfingerprinted = await client.get("/static/vendor/purify.es.js")
            plain_cc = unfingerprinted.headers.get("cache-control", "")
            assert "no-cache" in plain_cc

            purify = await client.get(
                "/static/vendor/purify.es.js?v=20261204",
                headers={"Accept-Encoding": "gzip"},
            )
            assert purify.status_code == 200
            assert purify.headers.get("content-encoding") == "gzip"
            cc = purify.headers.get("cache-control", "")
            assert "max-age=" in cc and "immutable" in cc
            raw_len = len(
                (REPO_ROOT / "src/nika/web/static/vendor/purify.es.js").read_bytes()
            )
            assert len(purify.content) == raw_len

            index = await client.get("/")
            assert "no-cache" in index.headers.get("cache-control", "")

            sse = await client.get(
                "/api/threads/web:perf/events?limit=1",
                headers={"Accept-Encoding": "gzip"},
            )
            assert sse.status_code == 200
            assert "gzip" not in sse.headers.get("content-encoding", "")
    finally:
        await ledger.close()


def test_highlight_lazy_loads_grammars_without_eager_static_imports() -> None:
    hl_path = REPO_ROOT / "src/nika/web/static/highlight.js"
    src = hl_path.read_text(encoding="utf-8")
    allowed = ("hljs-core.js", "hljs-plaintext.js")
    for line in src.splitlines():
        stripped = line.strip()
        if stripped.startswith("import ") and "./vendor/hljs-" in stripped:
            assert any(a in stripped for a in allowed), (
                f"eager grammar import found: {stripped}"
            )
    out = _run_node(
        f"import {{ highlightCode, loadLanguage }} from '{_STATIC}highlight.js';\n"
        "const before = highlightCode('def f():\\n  return 1', 'python');\n"
        "const p1 = loadLanguage('python');\n"
        "const p2 = loadLanguage('python');\n"
        "const samePromise = p1 === p2;\n"
        "await p1;\n"
        "const after = highlightCode('def f():\\n  return 1', 'python');\n"
        "const unknown = highlightCode('<x>', 'not-a-lang');\n"
        "process.stdout.write(JSON.stringify({ before, samePromise, after, unknown }));"
    )
    assert "hljs-keyword" not in out["before"]
    assert "def f():" in out["before"]
    assert out["samePromise"] is True
    assert '<span class="hljs-keyword">def</span>' in out["after"]
    assert out["unknown"] == "&lt;x&gt;"


def test_stream_markdown_lexes_only_unsettled_tail_incrementally() -> None:
    out = _run_node(
        f"import {{ createMarkdownRenderer, renderMarkdown }} from '{_STATIC}markdown.js';\n"
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        "let lexedChars = 0;\n"
        "const render = createMarkdownRenderer({\n"
        "  sanitize: (html) => html,\n"
        "  onLex: (n) => { lexedChars += n; },\n"
        "});\n"
        "const parts = [];\n"
        "for (let i = 0; i < 60; i++) {\n"
        "  parts.push('## Section ' + i + '\\n\\nParagraph **bold** ' + i + ' body.\\n\\n');\n"
        "  parts.push('```python\\ndef fn_' + i + '():\\n    return ' + i + '\\n```\\n\\n');\n"
        "}\n"
        "const full = parts.join('');\n"
        "const host = new FakeEl();\n"
        "const view = new MarkdownStreamView(fakeDoc, host, { render });\n"
        "for (let pos = 0; pos < full.length; pos += 97) {\n"
        "  view.update(full.slice(0, pos + 97), true);\n"
        "}\n"
        "view.finish(full);\n"
        "const finalHtml = host.children.map((c) => c.innerHTML).join('');\n"
        "const expected = render.blocks(full).map((b) => b.html).join('');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  fullLen: full.length, lexedChars, equal: finalHtml === expected,\n"
        "}));"
    )
    assert out["equal"] is True
    assert out["lexedChars"] > 0
    assert out["lexedChars"] < out["fullLen"] * 8, (
        f"lexed {out['lexedChars']} chars for {out['fullLen']}-char doc (O(N^2) regression)"
    )


def test_agent_bar_reuses_dom_when_status_signature_unchanged() -> None:
    out = _run_node(
        f"import {{ AgentBar }} from '{_STATIC}agent_bar.js';\n"
        "const host = new FakeEl();\n"
        "const bar = new AgentBar(fakeDoc, host, { onFocus: () => {} });\n"
        "bar.reset('web:card');\n"
        "bar.load({\n"
        "  focus_specialist: 'main',\n"
        "  agents: [{ specialist: 'main', session_id: 's1', status: 'running' }],\n"
        "});\n"
        "const firstBtn = host.children[0];\n"
        "for (let i = 0; i < 25; i++) {\n"
        "  bar.applyEvent({\n"
        "    kind: 'text_delta', specialist: 'main', session_id: 's1',\n"
        "    payload: { delta: 'x' },\n"
        "  });\n"
        "}\n"
        "const kept = host.children[0] === firstBtn;\n"
        "bar.applyEvent({\n"
        "  kind: 'final', specialist: 'main', session_id: 's1', payload: { text: 'ok' },\n"
        "});\n"
        "process.stdout.write(JSON.stringify({ kept, text: host.children[0].textContent }));"
    )
    assert out["kept"] is True
    assert "●" not in out["text"]


def test_stream_view_upgrades_highlight_when_grammar_loads() -> None:
    out = _run_node(
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        f"import {{ loadLanguage }} from '{_STATIC}highlight.js';\n"
        "const host = new FakeEl();\n"
        "const view = new MarkdownStreamView(fakeDoc, host);\n"
        "view.finish('```python\\ndef f(): pass\\n```');\n"
        "const before = host.children[0].innerHTML;\n"
        "await loadLanguage('python');\n"
        "await Promise.resolve();\n"
        "const after = host.children[0].innerHTML;\n"
        "process.stdout.write(JSON.stringify({ before, after }));"
    )
    assert "hljs-keyword" not in out["before"]
    assert '<span class="hljs-keyword">def</span>' in out["after"]


def test_feed_delta_scrolls_once_per_frame_not_per_token() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const rafs = mockAnimationFrames();\n"
        "const feed = makeFeedView(FeedView);\n"
        "let follows = 0;\n"
        "feed.scroller.follow = () => { follows += 1; };\n"
        "for (let i = 0; i < 20; i++) {\n"
        "  feed.applyEvent({\n"
        "    kind: 'text_delta', task_id: 't1', specialist: 'main', seq: i + 1,\n"
        "    payload: { delta: 'tok ' },\n"
        "  });\n"
        "}\n"
        "const beforeFlush = follows;\n"
        "for (const fn of [...rafs.values()]) { fn(); }\n"
        "process.stdout.write(JSON.stringify({ beforeFlush, afterFlush: follows }));"
    )
    assert out["beforeFlush"] == 0
    assert out["afterFlush"] == 1


def test_turn_steps_replay_defers_dom_writes_and_renders_rows_lazily() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "let innerSets = 0;\n"
        "const desc = Object.getOwnPropertyDescriptor(FakeEl.prototype, 'innerHTML');\n"
        "Object.defineProperty(FakeEl.prototype, 'innerHTML', {\n"
        "  get() { return desc.get.call(this); },\n"
        "  set(v) { innerSets++; desc.set.call(this, v); },\n"
        "});\n"
        "const feed = makeFeedView(FeedView);\n"
        "const events = [];\n"
        "let seq = 0;\n"
        "for (let s = 1; s <= 400; s++) {\n"
        "  events.push({ kind: 'step', task_id: 't1', specialist: 'main', seq: ++seq, payload: { step: s, status: 'running' } });\n"
        "  events.push({ kind: 'step', task_id: 't1', specialist: 'main', seq: ++seq, payload: { step: s, channel: 'tool_call', index: 0, name: 'bash', args_summary: '`ls`' } });\n"
        "  events.push({ kind: 'step', task_id: 't1', specialist: 'main', seq: ++seq, payload: { step: s, tools: [{ index: 0, name: 'bash', args_summary: '`ls`', done: true, is_error: false, duration_ms: 10 }] } });\n"
        "}\n"
        "events.push({ kind: 'final', task_id: 't1', specialist: 'main', seq: ++seq, payload: { text: 'done' } });\n"
        "feed.applyHistory([{ task_id: 't1', specialist: 'main', prompt: 'go', status: 'done' }], events);\n"
        "const steps = feed.turns.get('t1').steps;\n"
        "const collapsedRows = steps.list.children.length;\n"
        "const replayWrites = innerSets;\n"
        "const header = steps.toggle.textContent;\n"
        "steps.toggle.onclick();\n"
        "const expandedRows = steps.list.children.length;\n"
        "const firstRow = steps.list.children[0].innerHTML;\n"
        "const lastRow = steps.list.children[399].innerHTML;\n"
        "process.stdout.write(JSON.stringify({ collapsedRows, replayWrites, header, expandedRows, firstRow, lastRow }));"
    )
    assert out["collapsedRows"] == 0
    assert out["replayWrites"] <= 10
    assert out["header"] == "▸ 400 steps · done"
    assert out["expandedRows"] == 400
    assert out["firstRow"].startswith("├─ ")
    assert out["lastRow"].startswith("└─ ")
    assert "✓" in out["lastRow"]


def test_turn_steps_live_record_updates_only_touched_rows() -> None:
    out = _run_node(
        f"import {{ TurnSteps }} from '{_STATIC}steps.js';\n"
        "const steps = new TurnSteps(fakeDoc);\n"
        "steps.list.classList.remove('hidden');\n"
        "for (let s = 1; s <= 100; s++) {\n"
        "  steps.record({ step: s, status: 'running' });\n"
        "}\n"
        "let writes = 0;\n"
        "for (const info of steps.byNum.values()) {\n"
        "  const desc = Object.getOwnPropertyDescriptor(FakeEl.prototype, 'innerHTML');\n"
        "  Object.defineProperty(info.row, 'innerHTML', {\n"
        "    get() { return desc.get.call(this); },\n"
        "    set(v) { writes++; desc.set.call(this, v); },\n"
        "  });\n"
        "}\n"
        "steps.record({ step: 50, tools: [{ index: 0, name: 'bash', done: true, is_error: false, duration_ms: 5 }] });\n"
        "process.stdout.write(JSON.stringify({ writes }));"
    )
    assert out["writes"] <= 2


def test_index_preloads_critical_modules() -> None:
    html = (REPO_ROOT / "src/nika/web/static/index.html").read_text(
        encoding="utf-8"
    )
    for mod in ("app.js", "store.js", "turns.js", "sidebar.js", "composer.js"):
        assert f'<link rel="modulepreload" href="/static/{mod}" />' in html


async def test_static_gzip_cache_avoids_recompressing_unchanged_assets(
    tmp_path: Path, monkeypatch: object
) -> None:
    import gzip

    import pytest

    mp = pytest.MonkeyPatch()
    counter = {"calls": 0}
    original = gzip.compress

    def _counting_compress(data: bytes, *a: object, **kw: object) -> bytes:
        counter["calls"] += 1
        return original(data, *a, **kw)  # type: ignore[arg-type]

    mp.setattr(gzip, "compress", _counting_compress)
    try:
        app = create_http_app(
            HttpDaemonDeps(
                feishu_adapter=FeishuAdapter(
                    scheduler=_NoopScheduler(),  # type: ignore[arg-type]
                    allowlist=frozenset({"ou_owner"}),
                )
            )
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for _ in range(3):
                r = await client.get(
                    "/static/styles.css", headers={"Accept-Encoding": "gzip"}
                )
                assert r.status_code == 200
                assert r.headers.get("content-encoding") == "gzip"
                raw_cl = [
                    v
                    for k, v in r.headers.raw
                    if k.lower() == b"content-length"
                ]
                assert len(raw_cl) == 1
    finally:
        mp.undo()
    assert counter["calls"] <= 1


def test_chat_math_lazy_loads_once_and_reuses_settled_blocks() -> None:
    out = _run_node(
        f"import {{ createMarkdownRenderer }} from '{_STATIC}markdown.js';\n"
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        f"import {{ isKatexLoaded, loadKatex }} from '{_STATIC}math_render.js';\n"
        "let lexedChars = 0;\n"
        "let sanitizeCalls = 0;\n"
        "const render = createMarkdownRenderer({\n"
        "  sanitize: (h) => { sanitizeCalls++; return h; },\n"
        "  onLex: (n) => { lexedChars += n; },\n"
        "});\n"
        "const plainHost = new FakeEl('div');\n"
        "const plainView = new MarkdownStreamView(fakeDoc, plainHost, { render });\n"
        "plainView.finish('普通长消息 **加粗** `code`，价格 $100 和 $200。');\n"
        "const loadedAfterPlain = isKatexLoaded();\n"
        "plainView.dispose();\n"
        "const parts = [];\n"
        "for (let i = 0; i < 40; i++) {\n"
        "  parts.push('## 第 ' + i + ' 节 $x_' + i + '$\\n\\n$$y_' + i + ' = ' + i + '$$\\n\\n');\n"
        "}\n"
        "const full = parts.join('') + '尾部持续追加文本。';\n"
        "const host = new FakeEl('div');\n"
        "const view = new MarkdownStreamView(fakeDoc, host, { render });\n"
        "for (let pos = 0; pos < full.length; pos += 83) {\n"
        "  view.update(full.slice(0, pos + 83), true);\n"
        "}\n"
        "const p1 = loadKatex();\n"
        "const p2 = loadKatex();\n"
        "const samePromise = p1 === p2;\n"
        "await p1;\n"
        "view.finish(full);\n"
        "const firstEl = host.children[0];\n"
        "const callsAtFinish = sanitizeCalls;\n"
        "view.update(full + '再追加一段 $z$。', true);\n"
        "const keptSettledDom = host.children[0] === firstEl;\n"
        "const extraSettledSanitize = sanitizeCalls - callsAtFinish;\n"
        "view.dispose();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  loadedAfterPlain, loadedAfterMath: isKatexLoaded(), samePromise,\n"
        "  fullLen: full.length, lexedChars, keptSettledDom, extraSettledSanitize,\n"
        "}));"
    )
    assert out["loadedAfterPlain"] is False
    assert out["loadedAfterMath"] is True
    assert out["samePromise"] is True
    assert out["lexedChars"] < out["fullLen"] * 8
    assert out["keptSettledDom"] is True
    assert out["extraSettledSanitize"] <= 2


def test_chat_math_unclosed_delimiters_scale_linearly() -> None:
    for name in ("math_render.js", "markdown.js", "stream_markdown.js"):
        src = (
            REPO_ROOT / "src/nika/web/static" / name
        ).read_text(encoding="utf-8")
        for line in src.splitlines():
            if line.strip().startswith("import "):
                msg = f"eager KaTeX import in {name}: {line}"
                assert "katex" not in line, msg
    out = _run_node(
        f"import {{ performance }} from 'node:perf_hooks';\n"
        f"import {{ cpuUsage }} from 'node:process';\n"
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        f"import {{ stepDisplayMathFence }} from '{_STATIC}math_render.js';\n"
        "const timeIt = (fn) => {\n"
        "  const t0 = performance.now(); fn(); return performance.now() - t0;\n"
        "};\n"
        "const cpuMs = (fn) => {\n"
        "  const t0 = cpuUsage(); fn(); const d = cpuUsage(t0);\n"
        "  return (d.user + d.system) / 1000;\n"
        "};\n"
        "renderMarkdown('warmup $x$ \\\\(y\\\\)');\n"
        "const bench = (s) => Math.min(\n"
        "  cpuMs(() => renderMarkdown(s)),\n"
        "  cpuMs(() => renderMarkdown(s)),\n"
        "  cpuMs(() => renderMarkdown(s)),\n"
        ");\n"
        "const paren = [2000, 6000, 12000, 24000].map((n) => bench('\\\\(x'.repeat(n)));\n"
        "const bracket = [12000, 24000].map((n) => bench('\\\\[x'.repeat(n)));\n"
        "let fenceError = '';\n"
        "let longLineMs = 0;\n"
        "try {\n"
        "  const longDollars = '$'.repeat(100000);\n"
        "  longLineMs = timeIt(() => {\n"
        "    stepDisplayMathFence({}, longDollars);\n"
        "    const host = new FakeEl('div');\n"
        "    const view = new MarkdownStreamView(fakeDoc, host);\n"
        "    view.update(longDollars.slice(0, 50000), true);\n"
        "    view.finish(longDollars);\n"
        "    view.dispose();\n"
        "  });\n"
        "} catch (e) { fenceError = String(e && e.message || e); }\n"
        "process.stdout.write(JSON.stringify({ paren, bracket, fenceError, longLineMs }));"
    )
    assert out["fenceError"] == "", out
    p2000, p6000, p12000, p24000 = out["paren"]
    b12000, b24000 = out["bracket"]
    assert p6000 < 300, out
    assert p6000 < p2000 * 5 + 40, out
    assert p24000 < 500, out
    assert p24000 < p12000 * 3.5 + 20, out
    assert b24000 < 500, out
    assert b24000 < b12000 * 3.5 + 20, out
    assert out["longLineMs"] < 1500, out
