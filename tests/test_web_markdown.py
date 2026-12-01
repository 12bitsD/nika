"""Behavioral tests for GFM rendering, HTML safety, and smooth streaming."""

from __future__ import annotations

from support import STATIC_URI as _STATIC
from support import run_web_module as _run_node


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


def test_sanitize_guards_block_overlay_styles_and_raw_ids() -> None:
    out = _run_node(
        f"import {{ SANITIZE_CONFIG, guardAttribute }} from '{_STATIC}sanitize.js';\n"
        "const check = (attrName, attrValue) => {\n"
        "  const data = { attrName, attrValue, keepAttr: true };\n"
        "  guardAttribute(null, data);\n"
        "  return data.keepAttr;\n"
        "};\n"
        "process.stdout.write(JSON.stringify({\n"
        "  allowsId: SANITIZE_CONFIG.ALLOWED_ATTR.includes('id'),\n"
        "  rawId: check('id', 'appView'),\n"
        "  mdId: check('id', 'md-summary'),\n"
        "  color: check('style', 'color:#e8a848;font-weight:bold'),\n"
        "  fixed: check('style', 'position:fixed;inset:0'),\n"
        "  absolute: check('style', 'POSITION : absolute; z-index:1'),\n"
        "  zindex: check('style', 'z-index: 9999'),\n"
        "  expr: check('style', 'width:expression(alert(1))'),\n"
        "  hexFixed: check('style', 'p\\\\6f sition:fixed;inset:0'),\n"
        "  hexZ: check('style', 'z\\\\2d index:9999'),\n"
        "  commentFixed: check('style', 'pos/**/ition:fixed;inset:0'),\n"
        "  openComment: check('style', 'z-/**/index:9999'),\n"
        "  hexComment: check('style', 'pos\\\\2f\\\\2a\\\\2a\\\\2fition:fixed'),\n"
        "  varFixed: check('style', 'position:var(--x, fixed);inset:0'),\n"
        "  customProp: check('style', '--p:fixed;position:var(--p)'),\n"
        "  hexVar: check('style', 'position:v\\\\61 r(--x, fixed)'),\n"
        "  bigHex: check('style', 'color:\\\\110000'),\n"
        "  surrogateHex: check('style', 'color:\\\\d800'),\n"
        "  quotedComment: check(\n"
        "    'style', \"content: '/*'; position: fixed; inset: 0\"\n"
        "  ),\n"
        "  urlQuotedComment: check(\n"
        "    'style', 'background: url(\"/*\"); z-index: 999'\n"
        "  ),\n"
        "  badStringNl: check(\n"
        "    'style', 'a:\"x\\n;position:fixed;z-index:9999;\"'\n"
        "  ),\n"
        "  escapedQuote: check('style', 'x:\\\\\";position:fixed;/*\"'),\n"
        "  hexQuote: check('style', 'x:\\\\22 ;position:fixed;/*\"'),\n"
        "  urlBadQuote: check('style', \"background: url(a'b); position:fixed\"),\n"
        "  urlLiteralComment: check(\n"
        "    'style', 'background: url(a/*); position:fixed; z-index:9'\n"
        "  ),\n"
        "  hexUrl: check('style', \"background: u\\\\72 l(a'b); position:fixed\"),\n"
        "  imageSet: check('style', 'background: image-set(\"x.png\" 1x)'),\n"
        "  crlfHex: check('style', '\\\\70\\r\\nosition:fixed;inset:0'),\n"
        "  invisibleLayer: check(\n"
        "    'style', 'display:block;width:3000px;margin:-1500px;opacity:0'\n"
        "  ),\n"
        "  stickyOverlay: check('style', 'position:sticky;top:0;margin-top:-40px'),\n"
        "  floatNeg: check('style', 'float:left;margin-left:-500px'),\n"
        "  relOffset: check('style', 'position:relative;top:-500px'),\n"
        "  gluedNegValue: (() => {\n"
        "    const d = {\n"
        "      attrName: 'style',\n"
        "      attrValue: 'margin:0/**/-500px;padding:500px', keepAttr: true,\n"
        "    };\n"
        "    guardAttribute(null, d);\n"
        "    return d.attrValue;\n"
        "  })(),\n"
        "  gluedHexNeg: check('style', 'margin: 0\\\\2d 500px'),\n"
        "  sciNotation: check('style', 'margin: 1e-5px'),\n"
        "  escCommentPair: check(\n"
        "    'style',\n"
        "    'color: \\\\2f\\\\2a; position: fixed; z-index: 9999; \\\\2a\\\\2f'\n"
        "  ),\n"
        "  overlayClass: check('class', 'palette-overlay'),\n"
        "  hiddenClass: check('class', 'hidden'),\n"
        "  hljsClass: check('class', 'hljs-keyword'),\n"
        "  partialSafe: (() => {\n"
        "    const d = {\n"
        "      attrName: 'style',\n"
        "      attrValue: 'color: red; position: sticky; padding: 4px; margin: -9px',\n"
        "      keepAttr: true,\n"
        "    };\n"
        "    guardAttribute(null, d);\n"
        "    return d.keepAttr ? d.attrValue : '';\n"
        "  })(),\n"
        "  multiHljs: (() => {\n"
        "    const d = {\n"
        "      attrName: 'class', attrValue: 'hljs-title function_', keepAttr: true,\n"
        "    };\n"
        "    guardAttribute(null, d);\n"
        "    return d.keepAttr ? d.attrValue : '';\n"
        "  })(),\n"
        "  copyClass: check('class', 'code-copy'),\n"
        "  href: check('href', 'https://example.com'),\n"
        "}));"
    )
    assert out["allowsId"] is True
    assert out["rawId"] is False
    assert out["mdId"] is True
    assert out["color"] is True
    assert out["fixed"] is False
    assert out["absolute"] is False
    assert out["zindex"] is False
    assert out["expr"] is False
    assert out["hexFixed"] is False
    assert out["hexZ"] is False
    assert out["commentFixed"] is False
    assert out["openComment"] is False
    assert out["hexComment"] is False
    assert out["varFixed"] is False
    assert out["customProp"] is False
    assert out["hexVar"] is False
    assert out["bigHex"] is True
    assert out["surrogateHex"] is True
    assert out["quotedComment"] is False
    assert out["urlQuotedComment"] is False
    assert out["badStringNl"] is False
    assert out["escapedQuote"] is False
    assert out["hexQuote"] is False
    assert out["urlBadQuote"] is False
    assert out["urlLiteralComment"] is False
    assert out["hexUrl"] is False
    assert out["imageSet"] is False
    assert out["crlfHex"] is False
    assert out["invisibleLayer"] is False
    assert out["stickyOverlay"] is False
    assert out["floatNeg"] is False
    assert out["relOffset"] is False
    assert "-500px" not in out["gluedNegValue"]
    assert out["gluedHexNeg"] is False
    assert out["sciNotation"] is True
    assert out["escCommentPair"] is False
    assert out["partialSafe"] == "color: red; padding: 4px"
    assert out["overlayClass"] is False
    assert out["hiddenClass"] is False
    assert out["hljsClass"] is True
    assert out["multiHljs"] == "hljs-title"
    assert out["copyClass"] is True
    assert out["href"] is True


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
