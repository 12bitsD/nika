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
