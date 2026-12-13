"""Regression tests for offline Markdown courseware reading (KaTeX, Mermaid, TOC, relative SVG)."""

from __future__ import annotations

import asyncio
import subprocess
from contextlib import suppress
from pathlib import Path

import pytest
from support import STATIC_URI as _STATIC
from support import run_web_module as _run_node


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
        "drawer.preview._tocCount = (await import('" + _STATIC + "md_courseware.js')).buildHeadingToc(mdBoxEl, { doc: fakeDoc }).headings.length;\n"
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
    # Without a DOM sanitizer (Node), raw SVG is refused explicitly rather than injected.
    if first["cls"] == "md-mermaid":
        assert "<svg" in first["html"]
        assert "<script" not in first["html"]
    else:
        assert "安全净化" in first["text"]
        assert "<script" not in first["html"]
    assert bad["cls"] == "md-mermaid-error"
    assert "Mermaid 语法错误" in bad["text"]
    assert "not a valid diagram" in bad["text"]


def test_courseware_toc_navigation_and_relative_svg_with_missing_resource() -> None:
    out = _run_node(
        f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        "const md = [\n"
        "  '# 第一章 绪论', '', '![示意图](./figs/flow.svg)', '', '![缺图](./figs/missing.svg)', '',\n"
        "  '![外链](https://evil.example/x.svg)', '',\n"
        "  '## 1.1 背景', '', '内容', '', '### 1.1.1 细节', '', '#### 小结', '',\n"
        "  '# 第二章 方法', '', '[跳到背景](#md-11-背景)',\n"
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
        "const tocBuilt = (await import('" + _STATIC + "md_courseware.js')).buildHeadingToc(mdBoxEl, { doc: fakeDoc });\n"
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
        "process.stdout.write(JSON.stringify({\n"
        "  tocHidden, tocLabel, tocOpen, tocItems,\n"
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


@pytest.mark.skipif(not _find_chrome(), reason="Chrome/Chromium not installed")
async def test_real_browser_offline_math_mermaid_toc_and_svg(tmp_path: Path) -> None:
    """End-to-end in real Chromium: offline KaTeX, Mermaid, H1-H4 TOC, relative SVG."""
    import os
    import signal
    import socket

    import uvicorn
    import websockets
    from test_dashboard import _CdpClient

    from nika.auth import SingleUserAuth
    from nika.db import NikaLedger
    from nika.http_app import HttpDaemonDeps, create_http_app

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
            "graph TD; Start-->Done",
            "```",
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
    (course / "flow.mmd").write_text("graph LR; A-->B\n", encoding="utf-8")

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
    profile = tmp_path / "chrome-profile"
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
    try:
        ver_file = profile / "DevToolsActivePort"
        for _ in range(100):
            if ver_file.exists():
                lines = ver_file.read_text().splitlines()
                if len(lines) >= 2:
                    ws_url = f"ws://127.0.0.1:{lines[0]}{lines[1]}"
                    break
            await asyncio.sleep(0.05)
        assert ws_url, "Chrome DevTools port not ready"
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.05)
        import httpx

        port_line = ws_url.split("127.0.0.1:", 1)[1].split("/", 1)[0]
        async with httpx.AsyncClient() as hc:
            tabs = (await hc.get(f"http://127.0.0.1:{port_line}/json/list")).json()
        page_ws_url = next(t["webSocketDebuggerUrl"] for t in tabs if t.get("type") == "page")
        async with websockets.connect(page_ws_url, max_size=32 * 1024 * 1024) as ws:
            cdp = _CdpClient(ws)

            async def page_eval(expr: str) -> object:
                res = await cdp.cmd(
                    "Runtime.evaluate",
                    {"expression": expr, "returnByValue": True, "awaitPromise": True},
                )
                if "exceptionDetails" in res:
                    raise AssertionError(f"Browser JS error: {res['exceptionDetails']}")
                return res.get("result", {}).get("value")

            # Login to obtain session cookie, then open app shell.
            await cdp.cmd("Page.enable")
            await cdp.cmd("Page.navigate", {"url": f"http://127.0.0.1:{port}/#web%3Amd"})
            for _ in range(100):
                ready = await page_eval("document.readyState")
                if ready == "complete":
                    break
                await asyncio.sleep(0.05)
            login = await page_eval(
                "(async () => { const r = await fetch('/auth/login', { method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({password:'pw'}) }); return r.status; })()"
            )
            assert login == 200
            await cdp.cmd("Page.reload")
            await asyncio.sleep(0.5)
            result = await page_eval(
                """(async () => {
                  const { ArtifactPreviewController } = await import('/static/artifact_preview.js');
                  const { WorkspaceApiClient } = await import('/static/workspace_api.js');
                  const host = document.createElement('div');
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
                  await new Promise((r) => setTimeout(r, 200));
                  const katexCount = host.querySelectorAll('.katex').length;
                  const mmdSvg = Boolean(host.querySelector('.md-mermaid svg'));
                  const mmdScripts = host.querySelectorAll('.md-mermaid script, .md-mermaid foreignObject').length;
                  const tocCount = host.querySelectorAll('.ap-toc-item').length;
                  const tocHidden = pv.tocBtn.classList.contains('hidden');
                  pv.tocBtn.click();
                  const tocOpen = Boolean(host.querySelector('.ap-md-layout.toc-open'));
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
                  return {
                    katexCount, katexCssLoaded, mmdSvg, mmdScripts, mmdFileSvg,
                    tocCount, tocHidden, tocOpen,
                    flowLoaded: Boolean(flowImg && flowImg.complete && flowImg.naturalWidth > 0),
                    flowSrc: flowImg ? flowImg.getAttribute('src') : '',
                    extBlocked, missingNote, mathErr,
                    externalScripts: Array.from(document.scripts).map((s) => s.src).filter((u) => u && !u.startsWith(location.origin)),
                  };
                })()"""
            )
            assert isinstance(result, dict), result
            assert result["katexCount"] >= 2, result
            assert result["katexCssLoaded"] is True, result
            assert result["mmdSvg"] is True, result
            assert result["mmdFileSvg"] is True, result
            assert result["mmdScripts"] == 0, result
            assert result["tocCount"] == 5, result
            assert result["tocHidden"] is False, result
            assert result["tocOpen"] is True, result
            assert result["flowLoaded"] is True, result
            assert "figs%2Fflow.svg" in str(result["flowSrc"]), result
            assert result["extBlocked"] == 1, result
            assert result["missingNote"] is True, result
            assert result["mathErr"] is True, result
            assert result["externalScripts"] == [], result
    finally:
        server.should_exit = True
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)
        await asyncio.wait_for(serve_task, timeout=5)
        await ledger.close()
