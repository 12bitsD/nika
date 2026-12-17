"""Regression tests for offline Markdown courseware reading (KaTeX, Mermaid, TOC, relative SVG)."""

from __future__ import annotations

import asyncio
import subprocess
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_plain_note_renders_without_toc_or_rich_assets() -> None:
    out = _run_node(
        f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        f"import {{ extractMathSegments }} from '{_STATIC}md_courseware.js';\n"
        "const api = {\n"
        "  threadKey: 'web:t1', setThread() {}, invalidate() {},\n"
        "  fetchRaw: async () => ({ ok: true, status: 200, etag: '1', text: '# 标题\\n\\n只是一段普通笔记，价格 $100 和 $200，代码 `$x$` 不变。\\n' }),\n"
        "  rawUrl: (p) => '/raw?path=' + p,\n"
        "};\n"
        "const root = fakeDoc.createElement('div');\n"
        "fakeDoc.getElementById = (id) => id === 'wsArtifactPreview' ? root : null;\n"
        "const drawer = new WorkspaceDrawerController(fakeDoc, { innerWidth: 1600 }, { api });\n"
        "await drawer.preview.openPath('notes/plain.md');\n"
        "let mdBoxEl = null; const findMd = (e) => { if (String(e.className || '').includes('ap-md')) mdBoxEl = e; (e.children || []).forEach(findMd); }; findMd(root);\n"
        "const h1 = fakeDoc.createElement('h1'); h1.textContent = '标题'; mdBoxEl.appendChild(h1);\n"
        "drawer.preview._tocCount = (await import('"
        + _STATIC
        + "md_courseware.js')).buildHeadingToc(mdBoxEl, { doc: fakeDoc }).headings.length;\n"
        "drawer.preview._renderToolbar();\n"
        "const mdBox = root.textContent;\n"
        "const seg = extractMathSegments('价格 $100 与 `$x$`，以及 $a+b$。');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  tocCount: drawer.preview._tocCount,\n"
        "  tocHidden: drawer.preview.tocBtn.classList.contains('hidden'),\n"
        "  hasPrice: String(mdBoxEl?.innerHTML || '').includes('$100'),\n"
        "  mathCount: seg.items.length,\n"
        "  mathTex: seg.items.map((i) => i.tex),\n"
        "}));"
    )
    assert out["tocCount"] == 1
    assert out["tocHidden"] is True
    assert out["hasPrice"] is True
    assert out["mathCount"] == 1
    assert out["mathTex"] == ["a+b"]


def test_courseware_extracts_paren_and_bracket_math_delimiters() -> None:
    out = _run_node(
        f"import {{ extractMathSegments, hydrateMath }} from '{_STATIC}md_courseware.js';\n"
        f"import katex from '{_STATIC}vendor/katex.mjs';\n"
        "const seg = extractMathSegments('行内 \\\\(a+b\\\\) 与\\n\\n\\\\[\\nx = 1\\n\\\\]');\n"
        "const host = fakeDoc.createElement('div');\n"
        "const p = fakeDoc.createElement('p');\n"
        "p.appendChild(fakeDoc.createTextNode('MDMATHPLACEHOLDER0TOKEN'));\n"
        "p.appendChild(fakeDoc.createTextNode('MDMATHPLACEHOLDER1TOKEN'));\n"
        "host.appendChild(p);\n"
        "await hydrateMath(host, seg.items, { katex, doc: fakeDoc });\n"
        "const classes = [];\n"
        "const walk = (e) => { if (String(e.className || '').startsWith('md-math')) classes.push(e.className); (e.children || []).forEach(walk); };\n"
        "walk(host);\n"
        "process.stdout.write(JSON.stringify({ items: seg.items, classes }));"
    )
    assert [i["tex"] for i in out["items"]] == ["a+b", "x = 1"]
    assert out["classes"] == ["md-math", "md-math md-math-display"]


def test_math_katex_offline_render_and_syntax_error_reporting() -> None:
    out = _run_node(
        f"import {{ extractMathSegments, hydrateMath }} from '{_STATIC}md_courseware.js';\n"
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        f"import katex from '{_STATIC}vendor/katex.mjs';\n"
        "const src = '# 公式\\n\\n行内 $E=mc^2$ 与 _强调_ 对比 $a_i + b_j$。\\n\\n$$\\\\int_0^1 x^2 \\\\,dx = \\\\frac{1}{3}$$\\n\\n坏公式 $\\\\frac{1}{$ 结束。';\n"
        "const { masked, items } = extractMathSegments(src);\n"
        "const host = fakeDoc.createElement('div');\n"
        "host.innerHTML = renderMarkdown(masked);\n"
        "// Build minimal text-node tree from marked output paragraphs.\n"
        "const p1 = fakeDoc.createElement('p');\n"
        "p1.appendChild(fakeDoc.createTextNode('行内 MDMATHPLACEHOLDER0TOKEN 与 '));\n"
        "const em = fakeDoc.createElement('em'); em.textContent = '强调'; p1.appendChild(em);\n"
        "p1.appendChild(fakeDoc.createTextNode(' 对比 MDMATHPLACEHOLDER1TOKEN。'));\n"
        "const p2 = fakeDoc.createElement('p'); p2.appendChild(fakeDoc.createTextNode('MDMATHPLACEHOLDER2TOKEN'));\n"
        "const p3 = fakeDoc.createElement('p'); p3.appendChild(fakeDoc.createTextNode('坏公式 MDMATHPLACEHOLDER3TOKEN 结束。'));\n"
        "host.replaceChildren(p1, p2, p3);\n"
        "await hydrateMath(host, items, { katex, doc: fakeDoc });\n"
        "const spans = []; const walk = (e) => { if (String(e.className || '').includes('md-math')) spans.push({ cls: e.className, html: e.innerHTML || '', text: e.textContent || '' }); (e.children || []).forEach(walk); }; walk(host);\n"
        "process.stdout.write(JSON.stringify({ count: items.length, spans }));"
    )
    assert out["count"] == 4
    spans = out["spans"]
    assert "katex" in spans[0]["html"]
    assert spans[2]["cls"] == "md-math md-math-display"
    assert "katex-display" in spans[2]["html"]
    assert spans[3]["cls"] == "md-math-error"
    assert "公式语法错误" in spans[3]["text"]


def test_mermaid_blocks_sanitized_and_errors_reported() -> None:
    out = _run_node(
        f"import {{ hydrateMermaidBlocks }} from '{_STATIC}md_courseware.js';\n"
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        "const md = '```mermaid\\ngraph TD; A-->B\\n```\\n\\n```mermaid\\nnot a valid diagram [[[\\n```\\n';\n"
        "const html = renderMarkdown(md);\n"
        "const host = fakeDoc.createElement('div');\n"
        "const mkBlock = (code) => {\n"
        "  const b = fakeDoc.createElement('div'); b.className = 'code-block';\n"
        "  const l = fakeDoc.createElement('span'); l.className = 'code-lang'; l.textContent = 'mermaid';\n"
        "  const c = fakeDoc.createElement('code'); c.textContent = code;\n"
        "  b.append(l, c); host.appendChild(b);\n"
        "};\n"
        "mkBlock('graph TD; A-->B');\n"
        "mkBlock('not a valid diagram [[[');\n"
        "const mockMermaid = {\n"
        "  async render(_id, code) {\n"
        "    if (code.includes('not a valid')) throw new Error('Parse error on line 1');\n"
        "    return { svg: '<svg xmlns=\"http://www.w3.org/2000/svg\"><g><text>A</text></g><script>alert(1)</script></svg>' };\n"
        "  },\n"
        "};\n"
        "await hydrateMermaidBlocks(host, { mermaid: mockMermaid, doc: fakeDoc });\n"
        "const rendered = []; const walk = (e) => { if (e.className === 'md-mermaid' || e.className === 'md-mermaid-error') rendered.push({ cls: e.className, html: e.innerHTML || '', text: e.textContent || '' }); (e.children || []).forEach(walk); }; walk(host);\n"
        "process.stdout.write(JSON.stringify({ hasCodeLang: html.includes('mermaid'), rendered }));"
    )
    assert out["hasCodeLang"] is True
    first, bad = out["rendered"]
    # Without a DOM sanitizer (Node), raw SVG is refused explicitly
    # rather than injected.
    if first["cls"] == "md-mermaid":
        assert "<svg" in first["html"]
        assert "<script" not in first["html"]
    else:
        assert "安全净化" in first["text"]
        assert "<script" not in first["html"]
    assert bad["cls"] == "md-mermaid-error"
    assert "Mermaid 语法错误" in bad["text"]
    assert "not a valid diagram" in bad["text"]


def test_courseware_toc_navigation_and_relative_svg_with_missing_resource() -> (
    None
):
    out = _run_node(
        f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        "const md = [\n"
        "  '# 第一章 绪论', '', '![示意图](./figs/flow.svg)', '', '![缺图](./figs/missing.svg)', '',\n"
        "  '![外链](https://evil.example/x.svg)', '',\n"
        "  '## 1.1 背景', '', '内容', '', '### 1.1.1 细节', '', '#### 小结', '',\n"
        "  '# 第二章 方法', '', '[跳到背景](#11-背景)',\n"
        "].join('\\n');\n"
        "const api = {\n"
        "  threadKey: 'web:t1', setThread() {}, invalidate() {},\n"
        "  fetchRaw: async () => ({ ok: true, status: 200, etag: '1', text: md }),\n"
        "  rawUrl: (p) => '/api/threads/web:t1/workspace/raw?path=' + encodeURIComponent(p),\n"
        "};\n"
        "const root = fakeDoc.createElement('div');\n"
        "fakeDoc.getElementById = (id) => id === 'wsArtifactPreview' ? root : null;\n"
        "const drawer = new WorkspaceDrawerController(fakeDoc, { innerWidth: 1600 }, { api });\n"
        "await drawer.preview.openPath('course/ch1.md');\n"
        "let mdBoxEl = null; const findMd = (e) => { if (String(e.className || '').includes('ap-md')) mdBoxEl = e; (e.children || []).forEach(findMd); }; findMd(root);\n"
        "for (const [tag, txt] of [['h1','第一章 绪论'],['h2','1.1 背景'],['h3','1.1.1 细节'],['h4','小结'],['h1','第二章 方法']]) { const h = fakeDoc.createElement(tag); h.textContent = txt; mdBoxEl.appendChild(h); }\n"
        "for (const src of ['./figs/flow.svg', './figs/missing.svg', 'https://evil.example/x.svg']) { const im = fakeDoc.createElement('img'); im.removeAttribute = (k) => { delete im.attrs[k]; delete im[k]; }; im.setAttribute('src', src); mdBoxEl.appendChild(im); }\n"
        "drawer.preview._hardenMarkdown(mdBoxEl);\n"
        "const tocBuilt = (await import('"
        + _STATIC
        + "md_courseware.js')).buildHeadingToc(mdBoxEl, { doc: fakeDoc });\n"
        "drawer.preview._tocCount = tocBuilt.headings.length;\n"
        "root.appendChild(tocBuilt.nav);\n"
        "drawer.preview._renderToolbar();\n"
        "const tocHidden = drawer.preview.tocBtn.classList.contains('hidden');\n"
        "const tocLabel = drawer.preview.tocBtn.textContent;\n"
        "root.listeners.click({ target: { closest: (s) => s === '[data-ap-toc]' ? drawer.preview.tocBtn : null } });\n"
        "const tocOpen = drawer.preview.state.tocOpen;\n"
        "const tocItems = []; const imgs = [];\n"
        "const walk = (e) => {\n"
        "  if (String(e.className || '').includes('ap-toc-item')) tocItems.push({ depth: e.className, text: e.textContent, target: e.getAttribute('data-toc-target') });\n"
        "  if (e.tagName === 'IMG') imgs.push(e);\n"
        "  if (e.tagName === 'BUTTON' && String(e.className || '').includes('ap-ext-img')) imgs.push(e);\n"
        "  (e.children || []).forEach(walk);\n"
        "}; walk(root);\n"
        "// Fire error on the missing local SVG.\n"
        "const missing = imgs.find((i) => (i.getAttribute('src') || '').includes('missing.svg'));\n"
        "missing?.listeners?.error?.();\n"
        "const { resolveHeadingAnchor } = await import('"
        + _STATIC
        + "md_courseware.js');\n"
        "const anchorTarget = resolveHeadingAnchor(drawer.preview.stage, '#11-背景');\n"
        "const encodedTarget = resolveHeadingAnchor(drawer.preview.stage, '#%E7%AC%AC%E4%BA%8C%E7%AB%A0-%E6%96%B9%E6%B3%95');\n"
        "const missingAnchor = resolveHeadingAnchor(drawer.preview.stage, '#不存在');\n"
        "let scrolledTo = '';\n"
        "if (anchorTarget) anchorTarget.scrollIntoView = () => { scrolledTo = anchorTarget.getAttribute('id'); };\n"
        "const link = fakeDoc.createElement('a'); link.setAttribute('href', '#11-背景'); mdBoxEl.appendChild(link);\n"
        "root.listeners.click({ target: link, preventDefault() {} });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  tocHidden, tocLabel, tocOpen, tocItems,\n"
        "  anchorId: anchorTarget?.getAttribute('id') || '',\n"
        "  encodedId: encodedTarget?.getAttribute('id') || '',\n"
        "  missingAnchor: missingAnchor === null,\n"
        "  scrolledTo,\n"
        "  activeToc: tocItems.map((_, idx) => idx),\n"
        "  imgSrcs: imgs.map((i) => i.getAttribute('src') || i.textContent),\n"
        "  missingNote: root.textContent.includes('图片缺失或无法读取：course/figs/missing.svg'),\n  extImgTags: imgs.filter((i) => i.tagName === 'IMG' && String(i.getAttribute('src') || '').startsWith('http')).length,\n"
        "}));"
    )
    assert out["tocHidden"] is False
    assert out["tocLabel"] == "目录 (5)"
    assert out["tocOpen"] is True
    assert [t["depth"] for t in out["tocItems"]] == [
        "ap-toc-item ap-toc-d1",
        "ap-toc-item ap-toc-d2",
        "ap-toc-item ap-toc-d3",
        "ap-toc-item ap-toc-d4",
        "ap-toc-item ap-toc-d1",
    ]
    srcs = out["imgSrcs"]
    assert any("course%2Ffigs%2Fflow.svg" in s for s in srcs)
    assert any("course%2Ffigs%2Fmissing.svg" in s for s in srcs)
    assert any("外链图片已拦截" in s for s in srcs)
    assert out["extImgTags"] == 0
    assert out["missingNote"] is True
    assert out["anchorId"] == "md-11-背景"
    assert out["encodedId"] == "md-第二章-方法"
    assert out["missingAnchor"] is True
    assert out["scrolledTo"] == "md-11-背景"


def test_mermaid_strict_svg_text_config_and_foreign_object_stripping() -> None:
    out = _run_node(
        f"import {{ renderMermaidDiagram, sanitizeMermaidSvg }} from '{_STATIC}md_courseware.js';\n"
        "let cfg = null;\n"
        "globalThis.mermaid = { initialize(c) { cfg = c; }, async render() { return { svg: '<svg><text>中文</text></svg>' }; } };\n"
        "const host = fakeDoc.createElement('div');\n"
        "await renderMermaidDiagram(host, 'graph TD; A-->B', { doc: fakeDoc });\n"
        'const dirty = \'<svg xmlns="http://www.w3.org/2000/svg"><g class="node"><rect width="80" height="30"/><foreignObject><div>中文节点</div></foreignObject><text x="4" y="15">中文节点</text></g><g class="edgeLabel"><text>边标签</text></g><script>alert(1)</script></svg>\';\n'
        "const clean = sanitizeMermaidSvg(dirty);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  securityLevel: cfg.securityLevel,\n"
        "  htmlLabels: cfg.htmlLabels,\n"
        "  flowHtmlLabels: cfg.flowchart?.htmlLabels,\n"
        "  clean,\n"
        "}));"
    )
    assert out["securityLevel"] == "strict"
    assert out["htmlLabels"] is False
    assert out["flowHtmlLabels"] is False
    # Node fallback refuses raw SVG without DOM sanitizer rather than
    # injecting it.
    assert out["clean"] == ""


def _find_chrome() -> str:
    import shutil

    for cand in (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/usr/bin/chromium",
        shutil.which("chromium") or "",
        shutil.which("google-chrome") or "",
    ):
        if cand and Path(cand).exists():
            return cand
    return ""


async def _launch_chrome_page_ws(
    profile: Path,
) -> tuple[subprocess.Popen[bytes], str]:
    import httpx

    proc = await asyncio.to_thread(
        subprocess.Popen,
        [
            _find_chrome(),
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--remote-debugging-port=0",
            "--user-data-dir=" + str(profile),
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    ws_url = ""
    ver_file = profile / "DevToolsActivePort"
    for _ in range(100):
        if ver_file.exists():
            lines = ver_file.read_text().splitlines()
            if len(lines) >= 2:
                ws_url = f"ws://127.0.0.1:{lines[0]}{lines[1]}"
                break
        await asyncio.sleep(0.05)
    assert ws_url, "Chrome DevTools port not ready"
    port_line = ws_url.split("127.0.0.1:", 1)[1].split("/", 1)[0]
    async with httpx.AsyncClient() as hc:
        tabs = (await hc.get(f"http://127.0.0.1:{port_line}/json/list")).json()
    page_ws = next(
        t["webSocketDebuggerUrl"] for t in tabs if t.get("type") == "page"
    )
    return proc, str(page_ws)


@pytest.mark.skipif(not _find_chrome(), reason="Chrome/Chromium not installed")
async def test_real_browser_offline_math_mermaid_toc_and_svg(
    tmp_path: Path,
) -> None:
    """End-to-end in real Chromium: offline KaTeX, Mermaid, H1-H4 TOC, relative SVG."""
    import socket

    import uvicorn
    import websockets

    from nika.storage.db import NikaLedger
    from nika.web.auth import SingleUserAuth
    from nika.web.http_app import HttpDaemonDeps, create_http_app
    from tests.test_dashboard import _CdpClient

    course = tmp_path / "course"
    (course / "figs").mkdir(parents=True)
    (course / "figs" / "flow.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="80" height="30">'
        '<rect width="80" height="30" fill="#cde"/></svg>',
        encoding="utf-8",
    )
    md = "\n".join(
        [
            "# 第一章 绪论",
            "",
            "行内公式 $E=mc^2$ 与块级公式：",
            "",
            "$$\\int_0^1 x^2 \\,dx = \\frac{1}{3}$$",
            "",
            "![流程](./figs/flow.svg)",
            "",
            "![缺失](./figs/missing.svg)",
            "",
            "![外链](https://evil.example/x.svg)",
            "",
            "```mermaid",
            'graph TD; Start["第一章 绪论"] -->|"推导 公式"| Done["实验 结论"]',
            "```",
            "",
            "[跳到背景](#11-背景)",
            "",
            *["补充段落，撑起滚动距离。"] * 30,
            "",
            "## 1.1 背景",
            "",
            "### 1.1.1 细节",
            "",
            "#### 小结",
            "",
            "# 第二章 方法",
            "",
            "坏公式 $\\frac{1}{$",
        ]
    )
    (course / "ch1.md").write_text(md, encoding="utf-8")
    (course / "flow.mmd").write_text(
        'graph LR; A["准备 课件"] -->|"重点 复习"| B["掌握 考点"]\n',
        encoding="utf-8",
    )

    auth = SingleUserAuth.from_plaintext("pw")
    ledger = NikaLedger(tmp_path / "md.db")
    await ledger.set_thread_workspace("web:md", "course")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=None,  # type: ignore[arg-type]
            auth=auth,
            ledger=ledger,
            workspace_roots=(tmp_path,),
        )
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    serve_task = asyncio.create_task(server.serve())
    proc, page_ws_url = await _launch_chrome_page_ws(
        tmp_path / "chrome-profile"
    )
    try:
        await _wait_uvicorn(server)
        async with websockets.connect(
            page_ws_url, max_size=32 * 1024 * 1024
        ) as ws:
            cdp = _CdpClient(ws)
            await cdp.cmd("Page.enable")
            await cdp.cmd(
                "Page.navigate", {"url": f"http://127.0.0.1:{port}/#web%3Amd"}
            )
            await cdp.wait_for("document.readyState === 'complete'")
            login = await cdp.eval(
                "(async () => { const r = await fetch('/auth/login', {"
                " method: 'POST', headers: {'Content-Type':'application/json'},"
                " body: JSON.stringify({password:'pw'}) }); return r.status; })()"
            )
            assert login == 200
            await cdp.cmd("Page.reload")
            await cdp.wait_for("document.readyState === 'complete'")
            result = await cdp.eval(
                """(async () => {
                  const { ArtifactPreviewController } = await import('/static/artifact_preview.js');
                  const { WorkspaceApiClient } = await import('/static/workspace_api.js');
                  const host = document.createElement('div');
                  host.style.cssText = 'position:fixed;left:0;top:0;width:860px;height:420px;z-index:99999;background:#fff;display:flex;flex-direction:column;';
                  document.body.appendChild(host);
                  const api = new WorkspaceApiClient(window.fetch.bind(window));
                  api.setThread('web:md');
                  const pv = new ArtifactPreviewController(document, host, { api, drawer: { activeTab: 'preview' } });
                  await pv.openPath('ch1.md');
                  for (let i = 0; i < 120; i++) {
                    if (host.querySelector('.md-mermaid svg') && host.querySelector('.md-math .katex')) break;
                    await new Promise((r) => setTimeout(r, 100));
                  }
                  await pv.openPath('ch1.md');
                  for (let i = 0; i < 120; i++) {
                    if (host.querySelector('.md-mermaid svg') && host.querySelector('.md-math .katex')) break;
                    await new Promise((r) => setTimeout(r, 100));
                  }
                  const loadedMain = await document.fonts.load('16px KaTeX_Main');
                  const loadedMath = await document.fonts.load('16px KaTeX_Math');
                  await new Promise((r) => setTimeout(r, 200));
                  const fontUrls = performance.getEntriesByType('resource')
                    .map((e) => e.name)
                    .filter((u) => u.includes('/static/vendor/fonts/KaTeX_'));
                  const katexCount = host.querySelectorAll('.katex').length;
                  const svgTextInfo = (rootSel) => Array.from(host.querySelectorAll(rootSel + ' text')).map((t) => {
                    const r = t.getBoundingClientRect();
                    const cs = getComputedStyle(t);
                    return { text: t.textContent || '', w: r.width, h: r.height, vis: cs.visibility, opacity: Number(cs.opacity || '1') };
                  });
                  const mmdSvg = Boolean(host.querySelector('.md-mermaid svg'));
                  const mmdScripts = host.querySelectorAll('.md-mermaid script, .md-mermaid foreignObject').length;
                  const mdTexts = svgTextInfo('.md-mermaid svg');
                  const tocCount = host.querySelectorAll('.ap-toc-item').length;
                  const tocHidden = pv.tocBtn.classList.contains('hidden');
                  pv.tocBtn.click();
                  const tocOpen = Boolean(host.querySelector('.ap-md-layout.toc-open'));
                  const anchorLink = host.querySelector('.ap-md a[href="#11-背景"]');
                  const bgHeading = host.querySelector('[id="md-11-背景"]');
                  anchorLink?.click();
                  for (let i = 0; i < 40; i++) {
                    await new Promise((r) => setTimeout(r, 50));
                    const hr = bgHeading?.getBoundingClientRect();
                    const sr = pv.stage.getBoundingClientRect();
                    if (pv.stage.scrollTop > 100 && hr && hr.top >= sr.top - 8 && hr.bottom <= sr.bottom + 8) break;
                  }
                  const stageRect = pv.stage.getBoundingClientRect();
                  const headRect = bgHeading?.getBoundingClientRect();
                  const anchorReached = Boolean(
                    bgHeading && headRect && pv.stage.scrollTop > 100
                    && headRect.top >= stageRect.top - 8
                    && headRect.bottom <= stageRect.bottom + 8
                  );
                  const anchorTocActive = Boolean(host.querySelector('.ap-toc-item.active[data-toc-target="md-11-背景"]'));
                  const imgs = Array.from(host.querySelectorAll('img'));
                  const flowImg = imgs.find((i) => i.src.includes('flow.svg'));
                  const extBlocked = host.querySelectorAll('[data-ap-ext-load]').length;
                  const missingNote = host.textContent.includes('图片缺失或无法读取：figs/missing.svg');
                  const mathErr = host.textContent.includes('公式语法错误');
                  const katexCssLoaded = Array.from(document.styleSheets).some((s) => (s.href || '').includes('katex.min.css'));
                  await pv.openPath('flow.mmd');
                  for (let i = 0; i < 80; i++) {
                    if (host.querySelector('.md-mermaid svg')) break;
                    await new Promise((r) => setTimeout(r, 50));
                  }
                  const mmdFileSvg = Boolean(host.querySelector('.md-mermaid svg'));
                  const mmdFileTexts = svgTextInfo('.md-mermaid svg');
                  const mmdFileForeign = host.querySelectorAll('.md-mermaid foreignObject, .md-mermaid script').length;
                  return {
                    katexCount, katexCssLoaded, mmdSvg, mmdScripts, mmdFileSvg, mmdFileForeign,
                    mdTexts, mmdFileTexts,
                    mainFontLoaded: loadedMain.length > 0 && document.fonts.check('16px KaTeX_Main'),
                    mathFontLoaded: loadedMath.length > 0 && document.fonts.check('16px KaTeX_Math'),
                    fontUrls,
                    tocCount, tocHidden, tocOpen, anchorReached, anchorTocActive,
                    anchorDebug: { hasLink: Boolean(anchorLink), hasHeading: Boolean(bgHeading), scrollTop: pv.stage.scrollTop, stageH: stageRect.height, headTop: headRect?.top, stageTop: stageRect.top, headBottom: headRect?.bottom, stageBottom: stageRect.bottom },
                    flowLoaded: Boolean(flowImg && flowImg.complete && flowImg.naturalWidth > 0),
                    flowSrc: flowImg ? flowImg.getAttribute('src') : '',
                    extBlocked, missingNote, mathErr,
                    externalScripts: Array.from(document.scripts).map((s) => s.src).filter((u) => u && !u.startsWith(location.origin)),
                  };
                })()"""
            )
            assert isinstance(result, dict), result
            _assert_courseware_probe(result)
    finally:
        server.should_exit = True
        _kill_proc_tree(proc)
        await asyncio.wait_for(serve_task, timeout=5)
        await ledger.close()


async def _wait_uvicorn(server: object) -> None:
    for _ in range(100):
        if getattr(server, "started", False):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("uvicorn did not start")


def _visible_svg_texts(items: list[dict[str, object]]) -> str:
    return "".join(
        str(t["text"])
        for t in items
        if float(str(t["w"])) > 0
        and float(str(t["h"])) > 0
        and t["vis"] == "visible"
        and float(str(t["opacity"])) > 0
    )


def _assert_courseware_probe(result: dict[str, Any]) -> None:
    assert result["katexCount"] >= 2, result
    assert result["katexCssLoaded"] is True, result
    assert result["mmdSvg"] is True, result
    assert result["mmdFileSvg"] is True, result
    assert result["mmdScripts"] == 0, result
    assert result["mmdFileForeign"] == 0, result
    visible_md = _visible_svg_texts(result["mdTexts"])
    for expected in ("第一章", "绪论", "推导", "公式", "实验", "结论"):
        assert expected in visible_md, (expected, result["mdTexts"])
    visible_file = _visible_svg_texts(result["mmdFileTexts"])
    for expected in ("准备", "课件", "重点", "复习", "掌握", "考点"):
        assert expected in visible_file, (expected, result["mmdFileTexts"])
    assert result["mainFontLoaded"] is True, result
    assert result["mathFontLoaded"] is True, result
    assert any(str(u).endswith(".woff2") for u in result["fontUrls"]), result[
        "fontUrls"
    ]
    assert result["anchorReached"] is True, result
    assert result["anchorTocActive"] is True, result
    assert result["tocCount"] == 5, result
    assert result["tocHidden"] is False, result
    assert result["tocOpen"] is True, result
    assert result["flowLoaded"] is True, result
    assert "figs%2Fflow.svg" in str(result["flowSrc"]), result
    assert result["extBlocked"] == 1, result
    assert result["missingNote"] is True, result
    assert result["mathErr"] is True, result
    assert result["externalScripts"] == [], result


def _find_uv() -> str:
    import shutil

    return shutil.which("uv") or (
        "/Users/user/.local/bin/uv"
        if Path("/Users/user/.local/bin/uv").exists()
        else ""
    )


_WHEEL_SERVER_SNIPPET = """
import json, sys
from pathlib import Path
import uvicorn
from starlette.applications import Starlette
from starlette.routing import Mount
import nika.web.web_ui as web_ui

site = Path(sys.argv[1]).resolve()
static_dir = Path(web_ui.__file__).resolve().parent / "static"
assert str(static_dir).startswith(str(site)), f"not serving installed wheel: {static_dir}"
css = (static_dir / "vendor" / "katex.min.css").read_text(encoding="utf-8")
assert "fonts/KaTeX_Main-Regular.woff2" in css
assert (static_dir / "vendor" / "fonts" / "KaTeX_Main-Regular.woff2").read_bytes()[:4] == b"wOF2"
lic = (static_dir / "vendor" / "LICENSE-katex.txt").read_text(encoding="utf-8")
assert "MIT License" in lic and "Khan Academy" in lic

app = Starlette(routes=[Mount("/static", app=web_ui.create_static_app())])
cfg = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
server = uvicorn.Server(cfg)

async def main():
    import asyncio
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    Path(sys.argv[2]).write_text(json.dumps({"port": port, "static": str(static_dir)}))
    await task

import asyncio
asyncio.run(main())
"""


def _build_and_verify_wheel(tmp_path: Path) -> tuple[Path, Path]:
    import re
    import sys
    import zipfile

    repo = Path(__file__).resolve().parents[1]
    dist = tmp_path / "dist"
    install_dir = tmp_path / "installed"
    uv = _find_uv()
    build = subprocess.run(
        [
            uv,
            "build",
            "--wheel",
            "--offline",
            "--out-dir",
            str(dist),
            str(repo),
        ],
        capture_output=True,
        timeout=120,
    )
    assert build.returncode == 0, build.stderr.decode()
    wheel = next(dist.glob("nika-*.whl"))

    css = (repo / "src/nika/web/static/vendor/katex.min.css").read_text(
        encoding="utf-8"
    )
    font_refs = sorted(set(re.findall(r"url\((fonts/[A-Za-z0-9_.-]+)\)", css)))
    assert len(font_refs) == 60
    with zipfile.ZipFile(wheel) as zf:
        names = set(zf.namelist())
        for rel in font_refs:
            entry = "nika/web/static/vendor/" + rel
            assert entry in names, entry
            assert len(zf.read(entry)) > 100
        for lic in ("katex", "mermaid", "dompurify", "highlightjs", "marked"):
            entry = f"nika/web/static/vendor/LICENSE-{lic}.txt"
            assert entry in names, entry
            assert len(zf.read(entry)) > 200
        katex_lic = zf.read("nika/web/static/vendor/LICENSE-katex.txt").decode(
            "utf-8"
        )
        assert "MIT License" in katex_lic and "Khan Academy" in katex_lic

    install = subprocess.run(
        [
            uv,
            "pip",
            "install",
            "--offline",
            "--no-deps",
            "--python",
            sys.executable,
            "--target",
            str(install_dir),
            str(wheel),
        ],
        capture_output=True,
        timeout=120,
    )
    assert install.returncode == 0, install.stderr.decode()
    assert (
        install_dir / "nika/web/static/vendor/fonts/KaTeX_Main-Regular.woff2"
    ).is_file()
    assert (install_dir / "nika/web/static/vendor/LICENSE-katex.txt").is_file()
    return repo, install_dir


async def _start_installed_static_server(
    tmp_path: Path, install_dir: Path
) -> tuple[subprocess.Popen[bytes], str]:
    import json
    import os
    import sys

    ready_file = tmp_path / "wheel-server.json"
    env = dict(os.environ)
    # Installed wheel first; keep existing site-packages only for ASGI deps.
    env["PYTHONPATH"] = os.pathsep.join([str(install_dir), *sys.path[1:]])
    srv = await asyncio.to_thread(
        subprocess.Popen,
        [
            sys.executable,
            "-c",
            _WHEEL_SERVER_SNIPPET,
            str(install_dir),
            str(ready_file),
        ],
        cwd=str(tmp_path),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    for _ in range(150):
        if ready_file.exists():
            info = json.loads(ready_file.read_text())
            assert info["static"].startswith(str(install_dir))
            return srv, f"http://127.0.0.1:{info['port']}"
        if srv.poll() is not None:
            err = srv.stderr.read().decode() if srv.stderr else "server exited"
            raise AssertionError(err)
        await asyncio.sleep(0.05)
    _kill_proc_tree(srv)
    raise AssertionError("installed-wheel static server did not start")


async def _assert_browser_loads_installed_fonts(
    tmp_path: Path, base: str
) -> None:
    import websockets

    from tests.test_dashboard import _CdpClient

    proc, page_ws = await _launch_chrome_page_ws(
        tmp_path / "chrome-wheel-profile"
    )
    try:
        async with websockets.connect(page_ws, max_size=16 * 1024 * 1024) as ws:
            cdp = _CdpClient(ws)
            await cdp.cmd("Page.enable")
            await cdp.cmd(
                "Page.navigate",
                {"url": f"{base}/static/vendor/LICENSE-katex.txt"},
            )
            await cdp.wait_for("document.readyState === 'complete'")
            result = await cdp.eval(
                """(async () => {
                  const link = document.createElement('link');
                  link.rel = 'stylesheet';
                  link.href = '/static/vendor/katex.min.css';
                  document.head.appendChild(link);
                  await new Promise((r) => { link.onload = r; link.onerror = r; });
                  const main = await document.fonts.load('16px KaTeX_Main');
                  const math = await document.fonts.load('16px KaTeX_Math');
                  const licText = document.body.textContent || '';
                  return {
                    mainLoaded: main.length > 0 && document.fonts.check('16px KaTeX_Main'),
                    mathLoaded: math.length > 0 && document.fonts.check('16px KaTeX_Math'),
                    licHasMit: licText.includes('MIT License'),
                  };
                })()"""
            )
            assert result["mainLoaded"] is True, result
            assert result["mathLoaded"] is True, result
            assert result["licHasMit"] is True, result
    finally:
        _kill_proc_tree(proc)


def _kill_proc_tree(proc: subprocess.Popen[bytes] | None) -> None:
    import os
    import signal

    if proc is None:
        return
    with suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait(timeout=5)


@pytest.mark.skipif(
    not _find_chrome() or not _find_uv(),
    reason="uv and headless Chrome required for offline wheel check",
)
async def test_wheel_bundles_katex_fonts_and_licenses_and_loads_offline(
    tmp_path: Path,
) -> None:
    """Build wheel offline, install into isolated target, verify fonts/licenses load."""
    import shutil

    import httpx

    repo, install_dir = await asyncio.to_thread(
        _build_and_verify_wheel, tmp_path
    )
    srv, base = await _start_installed_static_server(tmp_path, install_dir)
    try:
        async with httpx.AsyncClient() as hc:
            for fname in (
                "KaTeX_Main-Regular.woff2",
                "KaTeX_Math-Italic.woff2",
            ):
                resp = await hc.get(f"{base}/static/vendor/fonts/{fname}")
                assert resp.status_code == 200
                assert resp.content[:4] == b"wOF2"
        await _assert_browser_loads_installed_fonts(tmp_path, base)
    finally:
        _kill_proc_tree(srv)
        shutil.rmtree(repo / "build", ignore_errors=True)
        shutil.rmtree(repo / "src/nika.egg-info", ignore_errors=True)


@pytest.mark.skipif(not _find_chrome(), reason="Chrome/Chromium not installed")
async def test_real_browser_chat_stream_math_offline(tmp_path: Path) -> None:
    """Chat MarkdownStreamView renders offline KaTeX, local fonts/CSS, scrollable
    display math inside a narrow bubble, zero external network requests."""
    import socket

    import uvicorn
    import websockets

    from nika.storage.db import NikaLedger
    from nika.web.auth import SingleUserAuth
    from nika.web.http_app import HttpDaemonDeps, create_http_app
    from tests.test_dashboard import _CdpClient

    auth = SingleUserAuth.from_plaintext("pw")
    ledger = NikaLedger(tmp_path / "chat-math.db")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=None,  # type: ignore[arg-type]
            auth=auth,
            ledger=ledger,
            workspace_roots=(tmp_path,),
        )
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    serve_task = asyncio.create_task(server.serve())
    proc, page_ws_url = await _launch_chrome_page_ws(
        tmp_path / "chrome-chat-math"
    )
    try:
        await _wait_uvicorn(server)
        async with websockets.connect(
            page_ws_url, max_size=32 * 1024 * 1024
        ) as ws:
            cdp = _CdpClient(ws)
            await cdp.cmd("Page.enable")
            await cdp.cmd(
                "Page.navigate", {"url": f"http://127.0.0.1:{port}/"}
            )
            await cdp.wait_for("document.readyState === 'complete'")
            login = await cdp.eval(
                "(async () => { const r = await fetch('/auth/login', {"
                " method: 'POST', headers: {'Content-Type':'application/json'},"
                " body: JSON.stringify({password:'pw'}) }); return r.status; })()"
            )
            assert login == 200
            await cdp.cmd("Page.reload")
            await cdp.wait_for("document.readyState === 'complete'")
            result = await cdp.eval(
                """(async () => {
                  const { MarkdownStreamView } = await import('/static/stream_markdown.js');
                  performance.clearResourceTimings();
                  const bubble = document.createElement('div');
                  bubble.style.cssText = 'width:380px;max-width:380px;overflow:hidden;padding:12px;box-sizing:border-box;position:fixed;left:0;top:0;z-index:99999;';
                  const host = document.createElement('div');
                  host.className = 'agent-body';
                  bubble.appendChild(host);
                  document.body.appendChild(bubble);
                  const view = new MarkdownStreamView(document, host);
                  view.update('先看一段无公式文本：价格 $100 和 $200，代码 `$x$`。', true);
                  await new Promise((r) => setTimeout(r, 120));
                  const katexBeforeMath = performance.getEntriesByType('resource')
                    .filter((e) => e.name.includes('katex')).length;

                  const longTerm = Array.from({ length: 18 }, (_, i) => '\\\\frac{x_{' + i + '}}{\\\\sqrt{1 + y_{' + i + '}^2}}').join(' + ');
                  const full = [
                    '先看一段无公式文本：价格 $100 和 $200，代码 `$x$`。',
                    '',
                    '- **理论最快**：首屏速度可以做到和历史总量 $N$ 基本无关（$\\\\Theta(\\\\log N + V)$，$V$ 是眼睛看到的那一屏内容）',
                    '',
                    '行内 $E=mc^2$ 与 \\\\(a_i + b_j\\\\) 对比。',
                    '',
                    '$$\\\\int_0^1 x^2 \\\\,dx = \\\\frac{1}{3}$$',
                    '',
                    '\\\\[\\\\sum_{k=1}^n k = \\\\frac{n(n+1)}{2}\\\\]',
                    '',
                    '$$' + longTerm + '$$',
                    '',
                    '坏公式 $\\\\frac{1}{$ 结束。',
                    '',
                    '遮盖测试 $\\\\smash{\\\\rule[-500em]{1000em}{1000em}}$ 不应溢出。',
                  ].join('\\n');
                  for (let p = 0; p < full.length; p += 17) {
                    view.update(full.slice(0, p + 17), true);
                  }
                  view.finish(full);
                  for (let i = 0; i < 120; i++) {
                    if (host.querySelectorAll('.katex').length >= 8) break;
                    await new Promise((r) => setTimeout(r, 50));
                  }
                  await document.fonts.load('16px KaTeX_Main');
                  await document.fonts.load('16px KaTeX_Math');
                  const displays = Array.from(host.querySelectorAll('.md-math-display'));
                  const longDisplay = displays[displays.length - 1] || null;
                  const longStyle = longDisplay ? getComputedStyle(longDisplay) : {};
                  const resources = performance.getEntriesByType('resource').map((e) => e.name);
                  const katexModuleLoads = resources.filter((u) => u.includes('/vendor/katex.mjs')).length;
                  const fontUrls = resources.filter((u) => u.includes('/static/vendor/fonts/KaTeX_'));
                  const cssLoaded = Array.from(document.styleSheets).some((s) => (s.href || '').includes('katex.min.css'));
                  const themeColors = {};
                  for (const theme of ['amber', 'paper']) {
                    document.documentElement.setAttribute('data-theme', theme);
                    const firstKatex = host.querySelector('.katex');
                    const katexColor = firstKatex ? getComputedStyle(firstKatex).color : '';
                    const bodyColor = getComputedStyle(document.body).color;
                    themeColors[theme] = { katexColor, fg: getComputedStyle(document.documentElement).getPropertyValue('--fg').trim(), bodyColor };
                  }
                  const externalResources = resources.filter((u) => !u.startsWith(location.origin) && !u.startsWith('data:') && !u.startsWith('blob:'));
                  const ruleEl = host.querySelector('.mord.rule');
                  const ruleHtml = ruleEl?.closest('.katex-html');
                  const clipPath = ruleHtml ? getComputedStyle(ruleHtml).clipPath : '';
                  const res = {
                    katexBeforeMath,
                    katexCount: host.querySelectorAll('.katex').length,
                    displayCount: displays.length,
                    errorCount: host.querySelectorAll('.md-math-error').length,
                    errorText: host.querySelector('.md-math-error')?.textContent || '',
                    currencyKept: host.textContent.includes('价格 $100 和 $200'),
                    codeKept: Array.from(host.querySelectorAll('code')).some((c) => c.textContent === '$x$'),
                    katexModuleLoads,
                    cssLoaded,
                    fontUrls,
                    mainFont: document.fonts.check('16px KaTeX_Main'),
                    mathFont: document.fonts.check('16px KaTeX_Math'),
                    bubbleClientWidth: bubble.clientWidth,
                    bubbleScrollWidth: bubble.scrollWidth,
                    longDisplayClientWidth: longDisplay ? longDisplay.clientWidth : 0,
                    longDisplayScrollWidth: longDisplay ? longDisplay.scrollWidth : 0,
                    longOverflowX: longStyle.overflowX || '',
                    longMaxWidth: longStyle.maxWidth || '',
                    shortDisplayAlign: displays[0] ? getComputedStyle(displays[0]).textAlign : '',
                    themeColors,
                    externalResources,
                    ruleClipped: clipPath !== '' && clipPath !== 'none',
                  };
                  view.dispose();
                  bubble.remove();
                  return res;
                })()"""
            )
            assert isinstance(result, dict), result
            assert result["katexBeforeMath"] == 0, result
            assert result["katexCount"] >= 9, result
            assert result["displayCount"] == 3, result
            assert result["ruleClipped"] is True, result
            assert result["errorCount"] == 1, result
            assert "公式语法错误" in result["errorText"], result
            assert result["currencyKept"] is True, result
            assert result["codeKept"] is True, result
            assert result["katexModuleLoads"] == 1, result
            assert result["cssLoaded"] is True, result
            assert result["mainFont"] is True, result
            assert result["mathFont"] is True, result
            assert any(str(u).endswith(".woff2") for u in result["fontUrls"]), result
            assert result["bubbleScrollWidth"] <= result["bubbleClientWidth"] + 1, result
            assert result["longDisplayScrollWidth"] > result["longDisplayClientWidth"], result
            assert result["longOverflowX"] == "auto", result
            assert result["shortDisplayAlign"] == "center", result
            assert result["themeColors"]["amber"]["katexColor"] != result["themeColors"]["paper"]["katexColor"], result
            assert result["externalResources"] == [], result
    finally:
        server.should_exit = True
        _kill_proc_tree(proc)
        await asyncio.wait_for(serve_task, timeout=5)
        await ledger.close()
