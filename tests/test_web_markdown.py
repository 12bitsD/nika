"""Behavioral tests for GFM rendering, HTML safety, and smooth streaming."""

from __future__ import annotations

import json
from typing import Any

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_markdown_renders_gfm_tables_nested_lists_and_tasks() -> None:
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        "const md = [\n"
        "  '| Col A | Col B |\\n|---|---|\\n| 1 | **two** |',\n"
        "  '- [x] done\\n- [ ] todo\\n  - nested child',\n"
        "  '**bold *italic*** and ~~gone~~\\n\\n---',\n"
        "].join('\\n\\n');\n"
        "process.stdout.write(JSON.stringify(renderMarkdown(md)));"
    )
    assert "<table>" in out
    assert "<th>Col A</th>" in out
    assert "<td><strong>two</strong></td>" in out
    assert 'type="checkbox"' in out
    assert "nested child" in out and out.count("<ul") >= 2
    assert "<strong>bold <em>italic</em></strong>" in out
    assert "<del>gone</del>" in out
    assert "<hr>" in out


def test_markdown_highlights_code_and_marks_html_previewable() -> None:
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        f"import {{ loadLanguage }} from '{_STATIC}highlight.js';\n"
        "await Promise.all([loadLanguage('python'), loadLanguage('xml')]);\n"
        "const md = '```python\\ndef hi():\\n  return \"<img onerror=1>\"\\n```'\n"
        "  + '\\n\\n```html\\n<div>hello</div>\\n```';\n"
        "process.stdout.write(JSON.stringify(renderMarkdown(md)));"
    )
    assert 'hljs-keyword">def</span>' in out
    assert "&lt;img onerror=1&gt;" in out
    assert "<img" not in out
    assert 'data-code-copy' in out
    assert 'data-code-preview' in out


def test_markdown_without_dom_fails_closed_on_raw_html() -> None:
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        "const dirty = '<script>alert(1)</script><b>bold</b>'\n"
        "  + ' <img src=x onerror=alert(1)>'\n"
        "  + ' [click](javascript:alert)';\n"
        "process.stdout.write(JSON.stringify(renderMarkdown(dirty)));"
    )
    assert "<script" not in out
    assert "<img" not in out
    assert 'href="javascript:' not in out
    assert "&lt;b&gt;bold&lt;/b&gt;" in out


def test_markdown_uses_injected_sanitizer_when_available() -> None:
    out = _run_node(
        f"import {{ createMarkdownRenderer }} from '{_STATIC}markdown.js';\n"
        "const calls = [];\n"
        "const render = createMarkdownRenderer({\n"
        "  sanitize: (html, cfg) => {\n"
        "    calls.push({ hasDetails: cfg.ALLOWED_TAGS.includes('details'), html });\n"
        "    return html.replace(/<script>[\\s\\S]*?<\\/script>/g, '');\n"
        "  },\n"
        "});\n"
        "const out = render('<details><summary>s</summary>ok</details>'\n"
        "  + '<script>bad()</script>');\n"
        "process.stdout.write(JSON.stringify({ calls, out }));"
    )
    assert len(out["calls"]) == 1
    assert out["calls"][0]["hasDetails"] is True
    assert "<details>" in out["out"]
    assert "<script>" not in out["out"]


def test_markdown_allows_colons_in_relative_links_and_anchors() -> None:
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        "process.stdout.write(JSON.stringify(\n"
        "  renderMarkdown('[a](/docs/part:2) [b](#sec:1) [c](javascript:alert)')));"
    )
    assert '<a href="/docs/part:2">a</a>' in out
    assert '<a href="#sec:1">b</a>' in out
    assert 'href="javascript:' not in out


def test_markdown_keeps_reference_links_in_incremental_blocks() -> None:
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        "const md = 'First para.\\n\\nSee [docs][ref].\\n\\n'\n"
        "  + '[ref]: https://example.com';\n"
        "const blocks = renderMarkdown.blocks(md);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  count: blocks.length,\n"
        "  html: blocks.map((b) => b.html).join(''),\n"
        "}));"
    )
    assert out["count"] >= 2
    assert "First para." in out["html"]
    assert 'href="https://example.com"' in out["html"]


def _check_style_attrs(cases: dict[str, list[str]]) -> Any:
    payload = json.dumps(cases)
    return _run_node(
        f"import {{ SANITIZE_CONFIG, guardAttribute }} from '{_STATIC}sanitize.js';\n"
        f"const cases = {payload};\n"
        "const out = {};\n"
        "for (const [k, v] of Object.entries(cases)) {\n"
        "  const [attrName, attrValue] = v;\n"
        "  const data = { attrName, attrValue, keepAttr: true };\n"
        "  guardAttribute(null, data);\n"
        "  out[k] = data.keepAttr ? data.attrValue : false;\n"
        "}\n"
        "out.allowsId = SANITIZE_CONFIG.ALLOWED_ATTR.includes('id');\n"
        "process.stdout.write(JSON.stringify(out));"
    )


def test_sanitize_guards_block_overlay_styles_and_raw_ids() -> None:
    out = _check_style_attrs({
        "rawId": ["id", "appView"],
        "mdId": ["id", "md-summary"],
        "color": ["style", "color:#e8a848;font-weight:bold"],
        "fixed": ["style", "position:fixed;inset:0"],
        "absolute": ["style", "POSITION : absolute; z-index:1"],
        "expr": ["style", "width:expression(alert(1))"],
        "hexFixed": ["style", "p\\6f sition:fixed;inset:0"],
        "commentFixed": ["style", "pos/**/ition:fixed;inset:0"],
        "hexComment": ["style", "pos\\2f\\2a\\2a\\2fition:fixed"],
        "varFixed": ["style", "position:var(--x, fixed);inset:0"],
        "bigHex": ["style", "color:\\110000"],
        "surrogateHex": ["style", "color:\\d800"],
        "overlayClass": ["class", "palette-overlay"],
        "hljsClass": ["class", "hljs-keyword"],
        "multiHljs": ["class", "hljs-title function_"],
        "copyClass": ["class", "code-copy"],
        "href": ["href", "https://example.com"],
    })
    assert out["allowsId"] is True
    assert out["rawId"] is False
    assert out["mdId"] == "md-summary"
    assert "color: #e8a848" in out["color"]
    for key in (
        "fixed", "absolute", "expr", "hexFixed", "commentFixed",
        "hexComment", "varFixed", "overlayClass",
    ):
        assert out[key] is False, key
    assert out["bigHex"] == "color: \ufffd"
    assert out["surrogateHex"] == "color: \ufffd"
    assert out["hljsClass"] == "hljs-keyword"
    assert out["multiHljs"] == "hljs-title"
    assert out["copyClass"] == "code-copy"
    assert out["href"] == "https://example.com"


def test_sanitize_blocks_layout_hijack_and_css_math_bypasses() -> None:
    out = _check_style_attrs({
        "badStringNl": ["style", 'a:"x\n;position:fixed;z-index:9999;"'],
        "escapedQuote": ["style", 'x:\\";position:fixed;/*"'],
        "hexQuote": ["style", 'x:\\22 ;position:fixed;/*"'],
        "urlBadQuote": ["style", "background: url(a'b); position:fixed"],
        "urlComment": ["style", "background: url(a/*); position:fixed"],
        "crlfHex": ["style", "\\70\r\nosition:fixed;inset:0"],
        "invisible": [
            "style", "display:block;width:3000px;margin:-1500px;opacity:0",
        ],
        "sticky": ["style", "position:sticky;top:0;margin-top:-40px"],
        "floatNeg": ["style", "float:left;margin-left:-500px"],
        "relOffset": ["style", "position:relative;top:-500px"],
        "gluedNeg": ["style", "margin:0/**/-500px;padding:500px"],
        "gluedHexNeg": ["style", "margin: 0\\2d 500px"],
        "sciNotation": ["style", "margin: 1e-5px"],
        "calcMax": ["style", "margin-left: calc(0px - max(1px, 500px))"],
        "clampNeg": ["style", "margin: calc(0px - clamp(1px, 5px, 9px))"],
        "envFn": ["style", "margin-top: env(safe-area-inset-top)"],
        "rgbColor": ["style", "color: rgb(255, 0, 0)"],
        "escComment": ["style", "color: \\2f\\2a; position: fixed; \\2a\\2f"],
        "partialSafe": [
            "style", "color: red; position: sticky; padding: 4px; margin: -9px",
        ],
    })
    for key in (
        "badStringNl", "escapedQuote", "hexQuote", "urlBadQuote",
        "urlComment", "crlfHex", "invisible", "sticky", "floatNeg",
        "relOffset", "gluedHexNeg", "calcMax", "clampNeg", "envFn",
        "escComment",
    ):
        assert out[key] is False, key
    assert "-500px" not in out["gluedNeg"]
    assert out["sciNotation"] == "margin: 1e-5px"
    assert out["rgbColor"] == "color: rgb(255, 0, 0)"
    assert out["partialSafe"] == "color: red; padding: 4px"


def test_headings_get_safe_md_ids_and_anchor_click_resolves_them() -> None:
    out = _run_node(
        f"import {{ createMarkdownRenderer }} from '{_STATIC}markdown.js';\n"
        f"import {{ guardAttribute }} from '{_STATIC}sanitize.js';\n"
        f"import {{ bindInternalAnchors }} from '{_STATIC}controls.js';\n"
        "const render = createMarkdownRenderer({ sanitize: (h) => h });\n"
        "const html = render(\n"
        "  '## 背景\\n\\n## Setup & Usage\\n\\n## 100%\\n\\n' +\n"
        "  '## 使用 <kbd>Ctrl</kbd> 键\\n\\n[跳](#背景) [占比](#100%)'\n"
        ");\n"
        "const rawId = { attrName: 'id', attrValue: 'appView', keepAttr: true };\n"
        "const mdId = { attrName: 'id', attrValue: 'md-x', keepAttr: true };\n"
        "guardAttribute(null, rawId);\n"
        "guardAttribute(null, mdId);\n"
        "const root = new FakeEl();\n"
        "const scrolled = [];\n"
        "for (const id of ['md-背景', 'md-100']) {\n"
        "  fakeDoc.getElementById(id).scrollIntoView = () => scrolled.push(id);\n"
        "}\n"
        "bindInternalAnchors(root, fakeDoc);\n"
        "const click = (href) => {\n"
        "  const a = new FakeEl('a'); a.setAttribute('href', href);\n"
        "  let prevented = false;\n"
        "  root.listeners.click({\n"
        "    target: a, preventDefault: () => { prevented = true; },\n"
        "  });\n"
        "  return prevented;\n"
        "};\n"
        "const p1 = click('#背景');\n"
        "const p2 = click('#100%');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  html, rawKeep: rawId.keepAttr, mdKeep: mdId.keepAttr,\n"
        "  scrolled, p1, p2,\n"
        "}));"
    )
    assert 'id="md-背景"' in out["html"]
    assert 'id="md-setup-usage"' in out["html"]
    assert 'id="md-100"' in out["html"]
    assert 'id="md-使用-ctrl-键"' in out["html"]
    assert out["rawKeep"] is False
    assert out["mdKeep"] is True
    assert out["scrolled"] == ["md-背景", "md-100"]
    assert out["p1"] is True and out["p2"] is True


def test_block_renderer_caches_settled_blocks() -> None:
    out = _run_node(
        f"import {{ createMarkdownRenderer }} from '{_STATIC}markdown.js';\n"
        "let calls = 0;\n"
        "const render = createMarkdownRenderer({\n"
        "  sanitize: (html) => { calls++; return html; },\n"
        "});\n"
        "const first = render.blocks('# Title\\n\\n```python\\ndef ');\n"
        "const second = render.blocks(\n"
        "  '# Title\\n\\n```python\\ndef x():\\n  pass\\n```\\n\\nTail');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  firstCount: first.length, secondCount: second.length, calls,\n"
        "}));"
    )
    assert out["firstCount"] == 2
    assert out["secondCount"] == 3
    assert out["calls"] == 4


def test_block_cache_over_limit_keeps_settled_blocks_warm() -> None:
    out = _run_node(
        f"import {{ createMarkdownRenderer }} from '{_STATIC}markdown.js';\n"
        "let calls = 0;\n"
        "const render = createMarkdownRenderer({\n"
        "  sanitize: (html) => { calls++; return html; },\n"
        "});\n"
        "const paras = Array.from({ length: 256 }, (_, i) => 'para ' + i);\n"
        "render.blocks(paras.join('\\n\\n'));\n"
        "const warmCalls = calls;\n"
        "const grown = render.blocks(paras.concat('tail').join('\\n\\n'));\n"
        "const grownCalls = calls - warmCalls;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  warmCalls, grownCalls, blocks: grown.length,\n"
        "}));"
    )
    assert out["warmCalls"] == 256
    assert out["blocks"] == 257
    assert out["grownCalls"] == 1


def test_block_cache_key_separates_token_boundaries() -> None:
    out = _run_node(
        f"import {{ createMarkdownRenderer }} from '{_STATIC}markdown.js';\n"
        "const render = createMarkdownRenderer({ sanitize: (h) => h });\n"
        "const a = '<details>\\n<summary>s</summary>\\n\\n' +\n"
        "  'line one\\n# heading\\n\\n</details>';\n"
        "const b = '<details>\\n<summary>s</summary>\\n\\n' +\n"
        "  'line one\\nheading:# heading\\n\\n</details>';\n"
        "render.blocks(a);\n"
        "const html = render.blocks(b).map((blk) => blk.html).join('');\n"
        "process.stdout.write(JSON.stringify({ html }));"
    )
    assert "<h1" not in out["html"]
    assert "heading:# heading" in out["html"]


def test_pre_raw_text_tags_do_not_weld_following_blocks() -> None:
    out = _run_node(
        f"import {{ createMarkdownRenderer }} from '{_STATIC}markdown.js';\n"
        "let calls = 0;\n"
        "const render = createMarkdownRenderer({\n"
        "  sanitize: (h) => { calls++; return h; },\n"
        "});\n"
        "const doc = '<pre>\\n<div>unclosed snippet\\n</pre>\\n\\nPara 1\\n\\nPara 2';\n"
        "const blocks = render.blocks(doc);\n"
        "const before = calls;\n"
        "render.blocks(doc + '\\n\\nPara 3');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  count: blocks.length, delta: calls - before,\n"
        "}));"
    )
    assert out["count"] == 3
    assert out["delta"] == 1


def test_optional_end_tags_do_not_weld_following_blocks() -> None:
    out = _run_node(
        f"import {{ createMarkdownRenderer }} from '{_STATIC}markdown.js';\n"
        "let calls = 0;\n"
        "const render = createMarkdownRenderer({\n"
        "  sanitize: (h) => { calls++; return h; },\n"
        "});\n"
        "const ul = '<ul>\\n<li>one\\n<li>two\\n</ul>\\n\\npara 1\\n\\npara 2';\n"
        "const b1 = render.blocks(ul);\n"
        "const before = calls;\n"
        "render.blocks(ul + '\\n\\npara 3');\n"
        "const delta = calls - before;\n"
        "const b2 = render.blocks('<p>first\\n<p>second\\n\\npara 1\\n\\npara 2');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  n1: b1.length, delta, n2: b2.length,\n"
        "}));"
    )
    assert out["n1"] == 3
    assert out["delta"] == 1
    assert out["n2"] >= 3


def test_html_comments_and_quoted_gt_do_not_weld_blocks() -> None:
    out = _run_node(
        f"import {{ createMarkdownRenderer }} from '{_STATIC}markdown.js';\n"
        "let calls = 0;\n"
        "const render = createMarkdownRenderer({\n"
        "  sanitize: (h) => { calls++; return h; },\n"
        "});\n"
        "const c1 = render.blocks('<!-- <div> -->\\n\\npara 1\\n\\npara 2');\n"
        "const before1 = calls;\n"
        "render.blocks('<!-- <div> -->\\n\\npara 1\\n\\npara 2\\n\\npara 3');\n"
        "const delta1 = calls - before1;\n"
        "const c2 = render.blocks(\n"
        "  '<div title=\"> <span>\">\\n\\nhi\\n\\n</div>\\n\\npara 2');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  n1: c1.length, delta1, n2: c2.length,\n"
        "}));"
    )
    assert out["n1"] == 3
    assert out["delta1"] == 1
    assert out["n2"] == 2


def test_div_and_table_containers_keep_markdown_children() -> None:
    out = _run_node(
        f"import {{ createMarkdownRenderer }} from '{_STATIC}markdown.js';\n"
        "const render = createMarkdownRenderer({ sanitize: (h) => h });\n"
        "const divMd = '<div align=\"center\">\\n\\n**centered**\\n\\n</div>';\n"
        "const tblMd = '<table>\\n\\n<tr><td>\\n\\n- a\\n- b\\n\\n' +\n"
        "  '</td></tr>\\n\\n</table>';\n"
        "const join = (md) => render.blocks(md).map((b) => b.html).join('');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  div: join(divMd), divWhole: render(divMd),\n"
        "  tbl: join(tblMd), tblWhole: render(tblMd),\n"
        "}));"
    )
    assert out["div"] == out["divWhole"]
    div_start = out["div"].find('<div align="center">')
    div_end = out["div"].find("</div>")
    assert div_start != -1 and div_end != -1
    assert "<strong>centered</strong>" in out["div"][div_start:div_end]
    assert out["tbl"] == out["tblWhole"]
    tbl_start = out["tbl"].find("<table>")
    tbl_end = out["tbl"].find("</table>")
    assert tbl_start != -1 and tbl_end != -1
    assert "<li>a</li>" in out["tbl"][tbl_start:tbl_end]


def test_details_block_keeps_markdown_body_inside_container() -> None:
    out = _run_node(
        f"import {{ createMarkdownRenderer }} from '{_STATIC}markdown.js';\n"
        "const md = '<details>\\n<summary>详情</summary>\\n\\n- 甲\\n- 乙\\n\\n</details>';\n"
        "const sanitize = (html) => html;\n"
        "const render = createMarkdownRenderer({ sanitize });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  whole: render(md),\n"
        "  blocks: render.blocks(md).map((b) => b.html).join(''),\n"
        "}));"
    )
    for key in ("whole", "blocks"):
        html = out[key]
        start = html.find("<details>")
        end = html.find("</details>")
        assert start != -1 and end != -1
        inner = html[start:end]
        assert "<li>甲</li>" in inner and "<li>乙</li>" in inner


def test_sanitize_allows_hyphenated_css_fns_but_blocks_lookalikes() -> None:
    out = _check_style_attrs({
        "linear": ["style", "background: linear-gradient(90deg, red, blue)"],
        "radial": ["style", "background: radial-gradient(circle, red, blue)"],
        "colorMix": ["style", "color: color-mix(in srgb, red 50%, blue)"],
        "fakeLinear": ["style", "background: my-linear-gradient(red, blue)"],
        "fakeMix": ["style", "color: x-color-mix(in srgb, red, blue)"],
        "urlInside": ["style", "background: linear-gradient(red, url(x))"],
    })
    assert out["linear"] == "background: linear-gradient(90deg, red, blue)"
    assert out["radial"] == "background: radial-gradient(circle, red, blue)"
    assert out["colorMix"] == "color: color-mix(in srgb, red 50%, blue)"
    assert out["fakeLinear"] is False
    assert out["fakeMix"] is False
    assert out["urlInside"] is False


def test_formatted_and_escaped_shortcut_refs_rebind_settled_blocks() -> None:
    """PR #93 R1: refs split across inline tokens ([**b**][], [`x`], [a\\*b])
    must rebind settled paragraphs when their definition arrives later."""
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const rafs = mockAnimationFrames();\n"
        "const flush = () => {\n"
        "  for (const fn of [...rafs.values()]) fn();\n"
        "  rafs.clear();\n"
        "};\n"
        "const runCase = (p1, def) => {\n"
        "  const feed = makeFeedView(FeedView);\n"
        "  const full = p1 + '\\n\\n' + def + '\\n';\n"
        "  const chunks = [p1 + '\\n\\n[', def.slice(1) + '\\n'];\n"
        "  let seq = 1;\n"
        "  for (const c of chunks) {\n"
        "    feed.applyEvent({\n"
        "      kind: 'text_delta', task_id: 't1', seq: seq++,\n"
        "      payload: { delta: c, step: 1 },\n"
        "    });\n"
        "    flush();\n"
        "  }\n"
        "  feed.applyEvent({\n"
        "    kind: 'final', task_id: 't1', seq: seq++,\n"
        "    payload: { text: full },\n"
        "  });\n"
        "  return feed.turns.get('t1').body.innerHTML;\n"
        "};\n"
        "process.stdout.write(JSON.stringify({\n"
        "  escaped: runCase(\n"
        "    'Escaped \\\\[nope\\\\] and [a\\\\*b] here.',\n"
        "    '[a\\\\*b]: https://example.com/esc',\n"
        "  ),\n"
        "  boldCollapsed: runCase(\n"
        "    'See [**bold**][] here.',\n"
        "    '[**bold**]: https://example.com/bold',\n"
        "  ),\n"
        "  codeShortcut: runCase(\n"
        "    'See [`foo`] here.',\n"
        "    '[`foo`]: https://example.com/code',\n"
        "  ),\n"
        "  plain: runCase(\n"
        "    'See [plain] here.',\n"
        "    '[plain]: https://example.com/plain',\n"
        "  ),\n"
        "}));"
    )
    first_p = {k: v.split("</p>")[0] for k, v in out.items()}
    assert 'href="https://example.com/esc"' in first_p["escaped"]
    assert 'href="https://example.com/bold"' in first_p["boldCollapsed"]
    assert 'href="https://example.com/code"' in first_p["codeShortcut"]
    assert 'href="https://example.com/plain"' in first_p["plain"]
    assert 'href="https://example.com/nope"' not in out["escaped"]


def test_settled_code_block_refreshes_after_language_load() -> None:
    """PR #93 R1: a fenced block settled into IncrementalBlockStream before
    hljs-python loaded must be re-parsed once the grammar arrives."""
    out = _run_node(
        f"import {{ createMarkdownRenderer }} from '{_STATIC}markdown.js';\n"
        f"import {{ loadLanguage }} from '{_STATIC}highlight.js';\n"
        "const r = createMarkdownRenderer({ sanitize: (h) => h });\n"
        "const stream = r.createStream();\n"
        "const md = '```python\\nx = 1\\n```\\n\\nafter\\n';\n"
        "const before = stream.update(md, (t) => t, true)[0];\n"
        "await loadLanguage('python');\n"
        "const after = stream.update(md, (t) => t, false)[0];\n"
        "process.stdout.write(JSON.stringify({\n"
        "  pendingBefore: before.key.includes(':pending-hl'),\n"
        "  pendingAfter: after.key.includes(':pending-hl'),\n"
        "  hlAfter: after.html.includes('hljs-'),\n"
        "}));"
    )
    assert out["pendingBefore"] is True
    assert out["pendingAfter"] is False
    assert out["hlAfter"] is True


def test_chat_math_renders_boss_sentence_and_all_four_delimiters() -> None:
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        f"import {{ hydrateMathElements }} from '{_STATIC}math_render.js';\n"
        f"import katex from '{_STATIC}vendor/katex.mjs';\n"
        "const boss = '- **理论最快**：首屏速度可以做到和历史总量 $N$ 基本无关（$\\\\Theta(\\\\log N + V)$，$V$ 是眼睛看到的那一屏内容）';\n"
        "const md = [\n"
        "  boss,\n"
        "  '',\n"
        "  '行内 $E=mc^2$ 与 \\\\(a_i + b_j\\\\) 对比。',\n"
        "  '',\n"
        "  '$$\\\\int_0^1 x^2 \\\\,dx = \\\\frac{1}{3}$$',\n"
        "  '',\n"
        "  '$$\\na = 1\\n\\nb = 2\\n$$',\n"
        "  '',\n"
        "  '\\\\[\\n\\\\sum_{k=1}^n k = \\\\frac{n(n+1)}{2}\\n\\\\]',\n"
        "].join('\\n');\n"
        "const html = renderMarkdown(md);\n"
        "const host = fakeDoc.createElement('div');\n"
        "const spanMatches = [...html.matchAll(/<span data-md-math=\"(inline|block)\">([\\s\\S]*?)<\\/span>/g)];\n"
        "for (const m of spanMatches) {\n"
        "  const el = fakeDoc.createElement('span');\n"
        "  el.setAttribute('data-md-math', m[1]);\n"
        "  el.textContent = m[2].replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>');\n"
        "  host.appendChild(el);\n"
        "}\n"
        "const hydrated = hydrateMathElements(host, { katex, doc: fakeDoc });\n"
        "const modes = [];\n"
        "const walk = (e) => {\n"
        "  if (String(e.className || '').includes('md-math')) {\n"
        "    modes.push({ cls: e.className, hasKatex: (e.innerHTML || '').includes('class=\"katex'), display: (e.innerHTML || '').includes('katex-display') });\n"
        "  }\n"
        "  (e.children || []).forEach(walk);\n"
        "};\n"
        "walk(host);\n"
        "process.stdout.write(JSON.stringify({ html, hydrated, spans: spanMatches.length, modes }));"
    )
    assert out["spans"] == 8, out["html"]
    assert out["hydrated"] is True
    assert '<span data-md-math="inline">$N$</span>' in out["html"]
    assert "$\\Theta" in out["html"]
    assert out["modes"][0]["hasKatex"] is True
    assert out["modes"][0]["display"] is False
    block_modes = [m for m in out["modes"] if m["display"]]
    assert len(block_modes) == 3, out["modes"]
    assert all(m["cls"] == "md-math md-math-display" for m in block_modes)


def test_chat_math_block_adjacent_to_text_without_blank_line_hydrates() -> None:
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        f"import {{ hydrateMathElements }} from '{_STATIC}math_render.js';\n"
        f"import katex from '{_STATIC}vendor/katex.mjs';\n"
        "const md = [\n"
        "  '### 标题',\n"
        "  '$$D_x(y) = f(x, y)$$',\n"
        "  '读法：紧接正文，中间没有空行。',\n"
        "  '',\n"
        "  '$$\\na = 1\\nb = 2\\n$$',\n"
        "  '多行公式后面也紧跟正文。',\n"
        "].join('\\n');\n"
        "const html = renderMarkdown(md);\n"
        "const host = fakeDoc.createElement('div');\n"
        "const spanMatches = [...html.matchAll(/<span data-md-math=\"(inline|block)\">([\\s\\S]*?)<\\/span>/g)];\n"
        "for (const m of spanMatches) {\n"
        "  const el = fakeDoc.createElement('span');\n"
        "  el.setAttribute('data-md-math', m[1]);\n"
        "  el.textContent = m[2].replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>');\n"
        "  host.appendChild(el);\n"
        "}\n"
        "const hydrated = hydrateMathElements(host, { katex, doc: fakeDoc });\n"
        "const modes = [];\n"
        "const walk = (e) => {\n"
        "  if (String(e.className || '').includes('md-math')) {\n"
        "    modes.push({ cls: e.className, display: (e.innerHTML || '').includes('katex-display') });\n"
        "  }\n"
        "  (e.children || []).forEach(walk);\n"
        "};\n"
        "walk(host);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  html,\n"
        "  hydrated,\n"
        "  texts: spanMatches.map((m) => m[2]),\n"
        "  modes,\n"
        "  leftover: host.textContent,\n"
        "}));"
    )
    assert len(out["texts"]) == 2, out["html"]
    assert out["texts"] == ["$$D_x(y) = f(x, y)$$", "$$\na = 1\nb = 2\n$$"], out["texts"]
    assert out["hydrated"] is True
    assert len(out["modes"]) == 2, out["modes"]
    assert all(m["cls"] == "md-math md-math-display" for m in out["modes"])
    assert all(m["display"] is True for m in out["modes"])
    assert "$$" not in out["leftover"]


def test_chat_math_ignores_currency_code_and_escaped_dollars() -> None:
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        "const md = [\n"
        "  '价格 $100 和 $200，单件 $5，或 $foo 和 $bar 都不算公式。',\n"
        "  '',\n"
        "  '行内代码 `$x$` 与 `` `$$y$$` `` 保持原样，转义 \\\\$100 和 \\\\$x\\\\$ 也是字面量。',\n"
        "  '',\n"
        "  '```bash',\n"
        "  'echo $HOME $USER',\n"
        "  '$$',\n"
        "  'not math',\n"
        "  '$$',\n"
        "  '```',\n"
        "  '',\n"
        "  '    indented $code$ block',\n"
        "].join('\\n');\n"
        "const html = renderMarkdown(md);\n"
        "process.stdout.write(JSON.stringify({ html, mathCount: (html.match(/data-md-math=/g) || []).length }));"
    )
    assert out["mathCount"] == 0, out["html"]
    for literal in ("$100", "$200", "$5", "$foo", "$bar", "$HOME"):
        assert literal in out["html"], (literal, out["html"])
    assert "<code>$x$</code>" in out["html"]
    assert "<code>`$$y$$`</code>" in out["html"]
    assert "indented $code$ block" in out["html"]


def test_markdown_cjk_punctuation_does_not_block_emphasis_pairing() -> None:
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        "const samples = {\n"
        "  boss: '设 `D^(k)(u, y)` = 从节点 u 到 y、**最多走 k 条边（k 跳）**的最短代价。',\n"
        "  wrap: '中文**粗体（x）**中文',\n"
        "  tail: 'a、**bold（x）**b',\n"
        "  strike: '中文~~删除（x）~~中文',\n"
        "  math: '公式 $a*b*c$ 与**加粗（x）**并存',\n"
        "  ascii: 'a**bold(x)**b',\n"
        "  emTail: '_注意（重要）_。',\n"
        "  emComma: '中文、_斜体_，后文',\n"
        "  emParen: '（_斜体_）',\n"
        "  tildeRange: '3~5（约）~10',\n"
        "};\n"
        "const html = {};\n"
        "for (const [k, v] of Object.entries(samples)) html[k] = renderMarkdown(v);\n"
        "process.stdout.write(JSON.stringify(html));"
    )
    assert "<strong>最多走 k 条边（k 跳）</strong>" in out["boss"], out["boss"]
    assert "**" not in out["boss"], out["boss"]
    assert "从节点 u 到 y、" in out["boss"], out["boss"]
    assert out["wrap"].strip() == "<p>中文<strong>粗体（x）</strong>中文</p>"
    assert out["tail"].strip() == "<p>a、<strong>bold（x）</strong>b</p>"
    assert "<del>删除（x）</del>" in out["strike"], out["strike"]
    assert '<span data-md-math="inline">$a*b*c$</span>' in out["math"], out["math"]
    assert "<strong>加粗（x）</strong>" in out["math"], out["math"]
    # ASCII punctuation keeps plain CommonMark flanking: `)` before `**` still blocks.
    assert out["ascii"].strip() == "<p>a**bold(x)**b</p>"
    # `_` keeps its intraword rule and a lone `~` is not a strikethrough delimiter,
    # so CJK punctuation next to them must not be masked.
    assert out["emTail"].strip() == "<p><em>注意（重要）</em>。</p>"
    assert out["emComma"].strip() == "<p>中文、<em>斜体</em>，后文</p>"
    assert out["emParen"].strip() == "<p>（<em>斜体</em>）</p>"
    assert "<del>" not in out["tildeRange"], out["tildeRange"]
    assert "3~5（约）~10" in out["tildeRange"], out["tildeRange"]


def test_chat_math_blocks_xss_and_degrades_syntax_errors() -> None:
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        f"import {{ hydrateMathElements }} from '{_STATIC}math_render.js';\n"
        f"import katex from '{_STATIC}vendor/katex.mjs';\n"
        "const md = [\n"
        "  '$\\\\href{javascript:alert(1)}{click}$',\n"
        "  '',\n"
        "  '$\\\\htmlClass{evil}{x}$',\n"
        "  '',\n"
        "  '$\\\\includegraphics{https://evil.example/x.png}$',\n"
        "  '',\n"
        "  '$\\\\url{javascript:alert(1)}$',\n"
        "  '',\n"
        "  '$<img src=x onerror=alert(1)>$',\n"
        "  '',\n"
        "  '坏公式 $\\\\frac{1}{$ 结束。',\n"
        "].join('\\n');\n"
        "const html = renderMarkdown(md);\n"
        "const host = fakeDoc.createElement('div');\n"
        "for (const m of html.matchAll(/<span data-md-math=\"(inline|block)\">([\\s\\S]*?)<\\/span>/g)) {\n"
        "  const el = fakeDoc.createElement('span');\n"
        "  el.setAttribute('data-md-math', m[1]);\n"
        "  el.textContent = m[2].replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>');\n"
        "  host.appendChild(el);\n"
        "}\n"
        "hydrateMathElements(host, { katex, doc: fakeDoc });\n"
        "const outHtml = host.innerHTML;\n"
        "const outText = host.textContent;\n"
        "const errors = [];\n"
        "const walk = (e) => { if (e.className === 'md-math-error') errors.push(e.textContent); (e.children || []).forEach(walk); };\n"
        "walk(host);\n"
        "process.stdout.write(JSON.stringify({ html, outHtml, outText, errors }));"
    )
    for bad in (
        "<a ", 'href="javascript:', "href='javascript:", "xlink:href",
        "<img", "<script", 'class="evil"', "<img src=x onerror=alert(1)>",
    ):
        assert bad not in out["outHtml"], (bad, out["outHtml"])
    assert len(out["errors"]) == 1, out
    assert "公式语法错误" in out["errors"][0]
    assert "$\\frac{1}{$" in out["errors"][0]


def test_chat_math_lazy_loads_once_and_hydrates_stream_view() -> None:
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        f"import {{ isKatexLoaded, loadKatex }} from '{_STATIC}math_render.js';\n"
        "const loadedInitially = isKatexLoaded();\n"
        "const plainHtml = renderMarkdown('价格 $100 和 $200，普通文本 `code`。');\n"
        "const loadedAfterPlain = isKatexLoaded();\n"
        "const host = new FakeEl('div');\n"
        "const view = new MarkdownStreamView(fakeDoc, host);\n"
        "view.update('首屏与 $N$', true);\n"
        "const p1 = loadKatex();\n"
        "const p2 = loadKatex();\n"
        "const samePromise = p1 === p2;\n"
        "await p1;\n"
        "const loadedAfterMath = isKatexLoaded();\n"
        "view.finish('首屏与 $N$ 无关。');\n"
        "const finalHtml = host.children.map((c) => c.innerHTML).join('');\n"
        "view.dispose();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  loadedInitially, loadedAfterPlain, loadedAfterMath, samePromise, plainHtml, finalHtml,\n"
        "}));"
    )
    assert out["loadedInitially"] is False
    assert out["loadedAfterPlain"] is False
    assert out["samePromise"] is True
    assert out["loadedAfterMath"] is True
    assert "data-md-math" not in out["plainHtml"]
    assert '<span data-md-math="inline">$N$</span>' in out["finalHtml"]


def test_chat_math_streaming_unclosed_delimiters_and_frontier_safety() -> None:
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        "const full = [\n"
        "  '前文段落 $a+b$ 结束。',\n"
        "  '',\n"
        "  '$$',\n"
        "  'x = 1',\n"
        "  '',\n"
        "  'y = 2',\n"
        "  '$$',\n"
        "  '',\n"
        "  '中间 \\\\(c+d\\\\) 与未闭合 $e+f 后续文字仍在',\n"
        "  '下一行 $g+h$ 闭合。',\n"
        "].join('\\n');\n"
        "const host = new FakeEl('div');\n"
        "const view = new MarkdownStreamView(fakeDoc, host);\n"
        "let sawUnclosedSwallow = false;\n"
        "let errors = 0;\n"
        "for (let i = 1; i <= full.length; i += 5) {\n"
        "  const prefix = full.slice(0, i);\n"
        "  try {\n"
        "    view.update(prefix, true);\n"
        "  } catch { errors++; }\n"
        "  const htmlNow = host.children.map((c) => c.innerHTML).join('');\n"
        "  if (htmlNow.includes('md-math-error')) sawUnclosedSwallow = true;\n"
        "  if (prefix.endsWith('x = 1\\n\\ny') && host.children.length > 1) sawUnclosedSwallow = true;\n"
        "}\n"
        "view.finish(full);\n"
        "const got = host.children.map((c) => c.innerHTML).join('');\n"
        "const want = renderMarkdown(full);\n"
        "view.dispose();\n"
        "process.stdout.write(JSON.stringify({ got, want, errors, sawUnclosedSwallow }));"
    )
    assert out["errors"] == 0
    assert out["sawUnclosedSwallow"] is False
    assert out["got"] == out["want"]
    assert 'data-md-math="block"' in out["got"]
    assert "未闭合 $e+f 后续文字仍在" in out["got"]
    assert '<span data-md-math="inline">$g+h$</span>' in out["got"]


def test_chat_math_does_not_cross_code_links_or_blank_paragraphs() -> None:
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        "const cases = {\n"
        "  codeSpan: '$x is `a$b` and $y$',\n"
        "  linkUrl: '$x see [a](https://e.com/$y) and $z$',\n"
        "  strayBlock: '$$x\\n\\n正文段落保持原样。\\n\\n另一段 $$y = 1$$ 结束。',\n"
        "  realMultiline: '$$\\na = 1\\n\\nb = 2\\n$$',\n"
        "  trailingSpaces: '$$E=mc^2$$   \\n下行文字',\n"
        "};\n"
        "const out = {};\n"
        "for (const [k, v] of Object.entries(cases)) out[k] = renderMarkdown(v);\n"
        "process.stdout.write(JSON.stringify(out));"
    )
    assert "<code>a$b</code>" in out["codeSpan"], out["codeSpan"]
    assert '<span data-md-math="inline">$y$</span>' in out["codeSpan"]
    assert 'href="https://e.com/$y"' in out["linkUrl"], out["linkUrl"]
    assert ">a</a>" in out["linkUrl"]
    assert "正文段落保持原样。" in out["strayBlock"]
    assert out["strayBlock"].count('data-md-math="block"') == 1, (
        out["strayBlock"]
    )
    assert out["strayBlock"].startswith("<p>$$x</p>"), out["strayBlock"]
    assert out["realMultiline"].startswith('<span data-md-math="block">')
    assert out["trailingSpaces"].startswith('<span data-md-math="block">'), (
        out["trailingSpaces"]
    )


def test_chat_math_clamps_oversized_tex_rules() -> None:
    out = _run_node(
        f"import {{ hydrateMathElements }} from '{_STATIC}math_render.js';\n"
        f"import katex from '{_STATIC}vendor/katex.mjs';\n"
        "const host = fakeDoc.createElement('div');\n"
        "const el = fakeDoc.createElement('span');\n"
        "el.setAttribute('data-md-math', 'inline');\n"
        "el.textContent = '$\\\\rule[-500em]{1000em}{1000em}$';\n"
        "host.appendChild(el);\n"
        "hydrateMathElements(host, { katex, doc: fakeDoc });\n"
        "const visual = host.children[0].innerHTML.replace(/<annotation[\\s\\S]*?<\\/annotation>/g, '');\n"
        "process.stdout.write(JSON.stringify({ visual }));"
    )
    assert "1000em" not in out["visual"]
    assert "border-right-width:10em" in out["visual"]


def test_hydrate_math_elements_self_completes_after_lazy_load() -> None:
    out = _run_node(
        f"import {{ hydrateMathElements, isKatexLoaded }} from '{_STATIC}math_render.js';\n"
        "const host = fakeDoc.createElement('div');\n"
        "const el = fakeDoc.createElement('span');\n"
        "el.setAttribute('data-md-math', 'inline');\n"
        "el.textContent = '$N$';\n"
        "host.appendChild(el);\n"
        "const before = isKatexLoaded();\n"
        "hydrateMathElements(host, { doc: fakeDoc });\n"
        "for (let i = 0; i < 50 && host.children[0].className !== 'md-math'; i++) {\n"
        "  await Promise.resolve();\n"
        "}\n"
        "await Promise.resolve();\n"
        "process.stdout.write(JSON.stringify({ before, cls: host.children[0].className, html: host.children[0].innerHTML }));"
    )
    assert out["before"] is False
    assert out["cls"] == "md-math"
    assert 'class="katex"' in out["html"]


def test_chat_math_allows_leading_digits_but_keeps_currency_literal() -> None:
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        "const mathCases = ['$1+1=2$', '$2^n$', '$0.5$', '$2$ 倍与 $N$ 个'];\n"
        "const currencyCases = [\n"
        "  '$5 and $10', '$5, $10', '$5 $10', '单件 $100',\n"
        "  '价格 $100 和 $200', '价格 $100和$200',\n"
        "];\n"
        "process.stdout.write(JSON.stringify({\n"
        "  math: mathCases.map((s) => renderMarkdown(s)),\n"
        "  currency: currencyCases.map((s) => renderMarkdown(s)),\n"
        "}));"
    )
    for html in out["math"]:
        assert 'data-md-math="inline"' in html, html
    assert 'data-md-math="inline">$2^n$</span>' in out["math"][1]
    assert 'data-md-math="inline">$0.5$</span>' in out["math"][2]
    for html in out["currency"]:
        assert "data-md-math" not in html, html


def test_chat_math_frontier_container_and_codespan_consistency() -> None:
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        "const cases = {\n"
        "  multilineCode: '`code\\n$$\\nstill code`\\n\\npara two $a$\\n\\npara three',\n"
        "  backtickInMath: '$$\\n\\\\text{`$$`}\\n\\n后续段落 $x$\\n\\n结尾',\n"
        "  quoteMath: '> $$\\n> a = 1\\n>\\n> b = 2\\n> $$\\n\\n后文 $z$',\n"
        "  listMath: '- $$\\n  a = 1\\n\\n  b = 2\\n  $$\\n\\n后文 $z$',\n"
        "  orderedListMath: '1.  $$\\n    a = 1\\n\\n    b = 2\\n    $$\\n\\n后文',\n"
        "};\n"
        "const res = {};\n"
        "for (const [k, full] of Object.entries(cases)) {\n"
        "  const host = new FakeEl('div');\n"
        "  const view = new MarkdownStreamView(fakeDoc, host);\n"
        "  for (let p = 0; p < full.length; p += 3) view.update(full.slice(0, p + 3), true);\n"
        "  view.finish(full);\n"
        "  const got = host.children.map((c) => c.innerHTML).join('');\n"
        "  const want = renderMarkdown(full);\n"
        "  const settledBeforeEnd = view.stream.settledEntries.length;\n"
        "  res[k] = { equal: got === want, got, want, settledBeforeEnd };\n"
        "  view.dispose();\n"
        "}\n"
        "process.stdout.write(JSON.stringify(res));"
    )
    for key, item in out.items():
        assert item["equal"] is True, (key, item)
    for key in ("quoteMath", "listMath", "orderedListMath"):
        assert out[key]["got"].count('data-md-math="block"') == 1, out[key]
    assert out["multilineCode"]["settledBeforeEnd"] >= 1, out["multilineCode"]
    assert out["backtickInMath"]["settledBeforeEnd"] >= 1, out["backtickInMath"]
