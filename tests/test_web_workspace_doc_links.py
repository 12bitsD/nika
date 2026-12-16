"""Regression tests for clickable in-chat relative workspace document links."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import httpx

from nika.im.feishu import FeishuAdapter
from nika.storage.db import NikaLedger
from nika.web.auth import SingleUserAuth, write_auth_hash
from nika.web.http_app import HttpDaemonDeps, create_http_app
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_parse_workspace_href_accepts_relative_docs_and_rejects_unsafe() -> (
    None
):
    out = _run_node(
        f"import {{ parseWorkspaceHref }} from '{_STATIC}path_links.js';\n"
        "const accepted = [\n"
        "  'docs/design/memory-wiki-watch-evaluation.md',\n"
        "  './README.md',\n"
        "  'docs/design/report.md#L12-L30',\n"
        "  'src/nika/storage/db.py:42',\n"
        "  'docs/设计汇总.md#首版独立回放结论',\n"
        "].map(parseWorkspaceHref);\n"
        "const rejected = [\n"
        "  'https://example.com/docs/a.md',\n"
        "  'http://example.com/a.md',\n"
        "  'mailto:a@example.com',\n"
        "  '#section',\n"
        "  '/api/attachments/att_1',\n"
        "  '/etc/passwd',\n"
        "  '//evil.example/a.md',\n"
        "  '../../etc/passwd',\n"
        "  'docs/../../.env',\n"
        "  '.git/config',\n"
        "  'docs/secrets.txt',\n"
        "  'docs/%2e%2e/x.md',\n"
        "  'javascript:alert(1)',\n"
        "  'docs/design/',\n"
        "].map(parseWorkspaceHref);\n"
        "process.stdout.write(JSON.stringify({ accepted, rejected }));"
    )
    assert out["accepted"][0] == {
        "path": "docs/design/memory-wiki-watch-evaluation.md",
        "line": 1,
        "endLine": 0,
        "anchor": "",
        "preview": True,
    }
    assert out["accepted"][1]["path"] == "README.md"
    assert out["accepted"][2] == {
        "path": "docs/design/report.md",
        "line": 12,
        "endLine": 30,
        "anchor": "",
        "preview": False,
    }
    assert out["accepted"][3] == {
        "path": "src/nika/storage/db.py",
        "line": 42,
        "endLine": 0,
        "anchor": "",
        "preview": False,
    }
    assert out["accepted"][4] == {
        "path": "docs/设计汇总.md",
        "line": 1,
        "endLine": 0,
        "anchor": "#首版独立回放结论",
        "preview": True,
    }
    assert all(x is None for x in out["rejected"])


def test_chat_anchor_links_open_preview_and_keep_external_links() -> None:
    out = _run_node(
        "import {\n"
        "  linkifyWorkspaceAnchors, bindWorkspacePathLinks,\n"
        + f"}} from '{_STATIC}path_links.js';\n"
        "const host = fakeDoc.createElement('div');\n"
        "const mkA = (href, text) => {\n"
        "  const a = fakeDoc.createElement('a');\n"
        "  a.setAttribute('href', href);\n"
        "  a.textContent = text;\n"
        "  host.appendChild(a);\n"
        "  return a;\n"
        "};\n"
        "const docA = mkA(\n"
        "  'docs/design/memory-wiki-watch-evaluation.md',\n"
        "  '设计、版本与评测结果汇总');\n"
        "const extA = mkA('https://example.com/spec.md', '外部规范');\n"
        "const attA = mkA('/api/attachments/att_9', '附件');\n"
        "const codeA = mkA('src/nika/im/outbound.py:42', 'outbound.py:42');\n"
        "linkifyWorkspaceAnchors(host, fakeDoc);\n"
        "const previews = [];\n"
        "const opened = [];\n"
        "bindWorkspacePathLinks(host, {\n"
        "  onOpenPath: (p, opt) => opened.push([p, opt]),\n"
        "  onPreviewPath: (p, opt) => previews.push([p, opt]),\n"
        "});\n"
        "const click = (el) => {\n"
        "  let prevented = false;\n"
        "  host.listeners.click({\n"
        "    target: el, button: 0,\n"
        "    preventDefault: () => { prevented = true; },\n"
        "  });\n"
        "  return prevented;\n"
        "};\n"
        "const res = {\n"
        "  docPath: docA.getAttribute('data-ws-path'),\n"
        "  docPreview: docA.getAttribute('data-ws-preview'),\n"
        "  extPath: extA.getAttribute('data-ws-path'),\n"
        "  attPath: attA.getAttribute('data-ws-path'),\n"
        "  docPrevented: click(docA),\n"
        "  extPrevented: click(extA),\n"
        "  attPrevented: click(attA),\n"
        "  codePrevented: click(codeA),\n"
        "  previews, opened,\n"
        "};\n"
        "process.stdout.write(JSON.stringify(res));"
    )
    assert out["docPath"] == "docs/design/memory-wiki-watch-evaluation.md"
    assert out["docPreview"] == "1"
    assert out["extPath"] is None
    assert out["attPath"] is None
    assert out["docPrevented"] is True
    assert out["extPrevented"] is False
    assert out["attPrevented"] is False
    assert out["codePrevented"] is True
    assert out["previews"] == [
        ["docs/design/memory-wiki-watch-evaluation.md", {}]
    ]
    assert out["opened"] == [
        ["src/nika/im/outbound.py", {"line": 42, "endLine": 0}]
    ]


def test_stream_markdown_block_marks_relative_doc_anchor() -> None:
    out = _run_node(
        f"import {{ createMarkdownRenderer }} from '{_STATIC}markdown.js';\n"
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        "const origCreate = fakeDoc.createElement.bind(fakeDoc);\n"
        "fakeDoc.createElement = (tag) => {\n"
        "  const node = origCreate(tag);\n"
        "  if (tag === 'div') {\n"
        "    Object.defineProperty(node, 'innerHTML', {\n"
        "      get() { return this._innerHTML || ''; },\n"
        "      set(v) {\n"
        "        this._innerHTML = String(v);\n"
        "        this.children = [];\n"
        '        for (const m of this._innerHTML.matchAll(/<a\\s+href="([^"]+)"[^>]*>/g)) {\n'
        "          const a = origCreate('a');\n"
        "          a.setAttribute('href', m[1]);\n"
        "          this.appendChild(a);\n"
        "        }\n"
        "      },\n"
        "    });\n"
        "  }\n"
        "  return node;\n"
        "};\n"
        "const md = '[设计、版本与评测结果汇总](docs/design/memory-wiki-watch-evaluation.md)'\n"
        "  + ' and [ext](https://example.com/x)';\n"
        "const render = createMarkdownRenderer({ sanitize: (h) => h });\n"
        "const host = new FakeEl('div');\n"
        "const view = new MarkdownStreamView(fakeDoc, host, { render });\n"
        "view.finish(md);\n"
        "const anchors = [];\n"
        "const walk = (n) => {\n"
        "  if (n.tagName === 'A') anchors.push({\n"
        "    href: n.getAttribute('href'),\n"
        "    wsPath: n.getAttribute('data-ws-path'),\n"
        "    preview: n.getAttribute('data-ws-preview'),\n"
        "  });\n"
        "  (n.children || []).forEach(walk);\n"
        "};\n"
        "walk(host);\n"
        "process.stdout.write(JSON.stringify(anchors));"
    )
    assert len(out) == 2
    assert out[0]["wsPath"] == "docs/design/memory-wiki-watch-evaluation.md"
    assert out[0]["preview"] == "1"
    assert out[1]["wsPath"] is None


async def test_workspace_file_api_requires_auth_and_denies_escape(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    doc = ws / "docs" / "design"
    doc.mkdir(parents=True)
    (doc / "memory-wiki-watch-evaluation.md").write_text(
        "# Memory、Wiki、Watch\n\n正文内容\n", encoding="utf-8"
    )
    (ws / ".env").write_text("SECRET=1\n", encoding="utf-8")
    ledger = NikaLedger(tmp_path / "db" / "nika.storage.db")
    try:
        await ledger.ensure_thread(thread_key="web:doc_link", source="web")
        await ledger.set_thread_workspace("web:doc_link", str(ws))
        auth = SingleUserAuth.from_file(
            write_auth_hash(tmp_path / "auth.json", "pass-123")
        )
        deps = HttpDaemonDeps(
            feishu_adapter=FeishuAdapter(
                scheduler=cast(Any, None), allowlist=frozenset()
            ),
            auth=auth,
            ledger=ledger,
            workspace_roots=(ws,),
        )
        app = create_http_app(deps)
        transport = httpx.ASGITransport(app=app)
        url = "/api/threads/web:doc_link/workspace/file"
        params = {"path": "docs/design/memory-wiki-watch-evaluation.md"}
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test.local"
        ) as anon:
            assert (await anon.get(url, params=params)).status_code == 401
            login = await anon.post(
                "/auth/login", json={"password": "pass-123"}
            )
            cookie = login.cookies["nika_session"]
            authed = httpx.AsyncClient(
                transport=transport,
                base_url="http://test.local",
                cookies={"nika_session": cookie},
            )
            async with authed:
                ok = await authed.get(url, params=params)
                assert ok.status_code == 200
                joined = "\n".join(ok.json()["lines"])
                assert "Memory、Wiki、Watch" in joined
                raw = await authed.get(
                    "/api/threads/web:doc_link/workspace/raw",
                    params=params,
                )
                assert raw.status_code == 200
                assert "Memory、Wiki、Watch" in raw.text
                env_resp = await authed.get(url, params={"path": ".env"})
                assert env_resp.status_code in (400, 403, 404)
                esc = await authed.get(url, params={"path": "../../etc/passwd"})
                assert esc.status_code in (400, 403, 404)
    finally:
        await ledger.close()


def test_absolute_scratch_links_open_preview_with_single_request_target() -> None:
    out = _run_node(
        "globalThis.NodeFilter = { SHOW_TEXT: 4 };\n"
        "fakeDoc.createTextNode = (text) => Object.assign(new FakeEl('#text'), { nodeType: 3, textContent: text, data: text });\n"
        "fakeDoc.createTreeWalker = (root) => {\n"
        "  const nodes = [];\n"
        "  const visit = (el) => { for (const c of el.children || []) { if (c.nodeType === 3) nodes.push(c); else visit(c); } };\n"
        "  visit(root); let i = -1;\n"
        "  return { nextNode: () => (++i < nodes.length ? nodes[i] : null) };\n"
        "};\n"
        "const collectByAttr = (el, attr, out = []) => {\n"
        "  if (el.getAttribute && el.getAttribute(attr) !== null) out.push(el);\n"
        "  for (const c of el.children || []) collectByAttr(c, attr, out);\n"
        "  return out;\n"
        "};\n"
        f"import {{ parseInlineCodePath, parseWorkspaceHref, linkifyWorkspaceAnchors, linkifyInlineCodePaths, bindWorkspacePathLinks }} from '{_STATIC}path_links.js';\n"
        f"import {{ WorkspaceApiClient }} from '{_STATIC}workspace_api.js';\n"
        f"import {{ ArtifactPreviewController }} from '{_STATIC}artifact_preview.js';\n"
        "const abs = '/Users/user/.nika/scratch/pr124_review/nika-pr124-review.html';\n"
        "const inlineParsed = parseInlineCodePath(abs);\n"
        "const hrefParsed = parseWorkspaceHref(abs);\n"
        "const rejected = [\n"
        "  '/Users/user/.nika/secrets.env',\n"
        "  '/Users/user/.ssh/id_rsa',\n"
        "  '//evil.example/a.html',\n"
        "  '/etc/passwd',\n"
        "].map((s) => [parseInlineCodePath(s), parseWorkspaceHref(s)]);\n"
        "const host = fakeDoc.createElement('div');\n"
        "const a = fakeDoc.createElement('a');\n"
        "a.setAttribute('href', abs);\n"
        "a.textContent = 'HTML 报告';\n"
        "host.appendChild(a);\n"
        "linkifyWorkspaceAnchors(host, fakeDoc);\n"
        "const codeHost = fakeDoc.createElement('div');\n"
        "const codeEl = fakeDoc.createElement('code');\n"
        "codeEl.appendChild(fakeDoc.createTextNode(abs));\n"
        "codeHost.appendChild(codeEl);\n"
        "linkifyInlineCodePaths(codeHost, fakeDoc);\n"
        "const previews = [];\n"
        "const opened = [];\n"
        "const drawer = { browseTarget: '', setPreviewMax() {}, isPreviewMaximized() { return false; } };\n"
        "bindWorkspacePathLinks(host, { onPreviewPath: (p, opt) => previews.push([p, opt]) });\n"
        "bindWorkspacePathLinks(codeHost, { onOpenPath: (p, opt) => opened.push([p, opt]) });\n"
        "host.listeners.click({ target: a, button: 0, preventDefault() {} });\n"
        "const codeBtn = collectByAttr(codeHost, 'data-ws-path')[0];\n"
        "codeHost.listeners.click({ target: codeBtn, button: 0, preventDefault() {} });\n"
        "const urls = [];\n"
        "const api = new WorkspaceApiClient(async (url) => {\n"
        "  urls.push(url);\n"
        "  const u = new URL(url, 'http://test.local');\n"
        "  const tgt = u.searchParams.get('target') || '';\n"
        "  let body = { error: 'file_not_found', reason: 'workspace_missing' };\n"
        "  if (tgt === '/Users/user/.nika/scratch/pr124_review') {\n"
        "    return { ok: true, status: 200, headers: { get: () => 'e1' }, text: async () => '<h1>report</h1>' };\n"
        "  }\n"
        "  if (tgt === '/Users/user/.nika/scratch/card-b') {\n"
        "    body = { error: 'file_not_found', reason: 'workspace_outside_roots' };\n"
        "  }\n"
        "  return { ok: false, status: 404, headers: { get: () => null }, json: async () => body };\n"
        "});\n"
        "api.setThread('web:main-card');\n"
        "const preview = new ArtifactPreviewController(fakeDoc, fakeDoc.createElement('div'), { api, drawer });\n"
        "(async () => {\n"
        "  const [p1, opt1] = previews[0];\n"
        "  await preview.openPath(p1, opt1);\n"
        "  const okText = preview.state?.text || '';\n"
        "  const targetAfterOk = preview.state?.target || '';\n"
        "  await preview.openPath('secret.html', { target: '/Users/user/.nika/scratch/card-b' });\n"
        "  const deniedStatus = preview.state?.error || '';\n"
        "  await preview.openPath('README.md');\n"
        "  const clearedTarget = preview.state?.target;\n"
        "  const missingStatus = preview.state?.error || '';\n"
        "  process.stdout.write(JSON.stringify({\n"
        "    inlineParsed, hrefParsed, rejected, previews, opened,\n"
        "    browseTarget: api.browseTarget, urls, okText, targetAfterOk,\n"
        "    deniedStatus, clearedTarget, missingStatus,\n"
        "  }));\n"
        "})();"
    )
    expected_target = "/Users/user/.nika/scratch/pr124_review"
    assert out["inlineParsed"] == {
        "path": "nika-pr124-review.html",
        "target": expected_target,
        "line": 1,
        "endLine": 0,
    }
    assert out["hrefParsed"] == {
        "path": "nika-pr124-review.html",
        "target": expected_target,
        "line": 1,
        "endLine": 0,
        "anchor": "",
        "preview": True,
    }
    assert all(pair == [None, None] for pair in out["rejected"])
    assert out["previews"] == [
        ["nika-pr124-review.html", {"target": expected_target}],
    ]
    assert out["opened"] == [
        [
            "nika-pr124-review.html",
            {"line": 1, "endLine": 0, "target": expected_target},
        ],
    ]
    assert out["browseTarget"] == ""
    assert out["okText"] == "<h1>report</h1>"
    assert out["targetAfterOk"] == expected_target
    assert out["clearedTarget"] == ""
    assert "target=" + expected_target in out["urls"][0].replace("%2F", "/")
    assert "文件不存在" not in out["deniedStatus"]
    assert "不在当前卡片已授权" in out["deniedStatus"]
    assert "文件不存在" not in out["missingStatus"]
    assert "工作区目录不在已配置的工作区根下" in out["missingStatus"]


def test_code_viewer_preview_button_and_markdown_relative_link_keep_target() -> None:
    out = _run_node(
        f"import {{ WorkspaceApiClient }} from '{_STATIC}workspace_api.js';\n"
        f"import {{ CodeViewerController }} from '{_STATIC}code_viewer.js';\n"
        f"import {{ ArtifactPreviewController }} from '{_STATIC}artifact_preview.js';\n"
        f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        "FakeEl.prototype.removeAttribute = function(k) { delete this.attrs[k]; delete this[k]; };\n"
        "const sc = '/Users/user/.nika/scratch/pr124_review';\n"
        "const origCreate = fakeDoc.createElement.bind(fakeDoc);\n"
        "fakeDoc.createElement = (tag) => {\n"
        "  const node = origCreate(tag);\n"
        "  if (tag === 'div') {\n"
        "    Object.defineProperty(node, 'innerHTML', {\n"
        "      get() { return this._innerHTML || ''; },\n"
        "      set(v) {\n"
        "        this._innerHTML = String(v);\n"
        "        this.children = [];\n"
        '        for (const m of this._innerHTML.matchAll(/<a\\s+href="([^"]+)"[^>]*>/g)) {\n'
        "          const a = origCreate('a');\n"
        "          a.setAttribute('href', m[1]);\n"
        "          this.appendChild(a);\n"
        "        }\n"
        "      },\n"
        "    });\n"
        "  }\n"
        "  return node;\n"
        "};\n"
        "const urls = [];\n"
        "const api = new WorkspaceApiClient(async (url) => {\n"
        "  urls.push(url);\n"
        "  const u = new URL(url, 'http://test.local');\n"
        "  if (u.pathname.endsWith('/workspace/file')) {\n"
        "    return { ok: true, status: 200, json: async () => ({ available: true, lines: ['<h1>hi</h1>'], total_lines: 1, offset: 1, lang: 'html' }) };\n"
        "  }\n"
        "  const p = u.searchParams.get('path') || '';\n"
        "  const body = p.endsWith('.md') ? '[Sub](sub/page.md)' : '<h1>hi</h1>';\n"
        "  return { ok: true, status: 200, headers: { get: () => 'e1' }, text: async () => body };\n"
        "});\n"
        "api.setThread('web:main-card');\n"
        "const findAttr = (el, attr) => {\n"
        "  if (el.getAttribute && el.getAttribute(attr) !== null) return el;\n"
        "  for (const c of el.children || []) { const hit = findAttr(c, attr); if (hit) return hit; }\n"
        "  return null;\n"
        "};\n"
        "const previewEvents = [];\n"
        "const cvRoot = fakeDoc.createElement('div');\n"
        "const cv = new CodeViewerController(fakeDoc, cvRoot, {\n"
        "  api, onPreviewPath: (p, opt) => previewEvents.push([p, opt]),\n"
        "});\n"
        "const drawer = Object.create(WorkspaceDrawerController.prototype);\n"
        "drawer.openTab = () => {};\n"
        "const pvRoot = fakeDoc.createElement('div');\n"
        "const preview = new ArtifactPreviewController(fakeDoc, pvRoot, {\n"
        "  api, drawer,\n"
        "  onOpenPreviewPath: (path, opt) => drawer.openPreviewPath(path, opt),\n"
        "});\n"
        "drawer.preview = preview;\n"
        "(async () => {\n"
        "  await cv.openPath('report.html', { target: sc });\n"
        "  const cvTarget = cv.state?.target;\n"
        "  const btn = findAttr(cvRoot, 'data-cv-preview');\n"
        "  cvRoot.listeners.click({ target: btn, button: 0, preventDefault() {} });\n"
        "  await cv.openPath('plain.py');\n"
        "  const cvCleared = cv.state?.target;\n"
        "  await preview.openPath('index.md', { target: sc });\n"
        "  const mdLink = findAttr(preview.stage, 'data-ap-md-link');\n"
        "  const mdHref = mdLink?.getAttribute('data-ap-md-link') || '';\n"
        "  pvRoot.listeners.click({ target: mdLink, button: 0, preventDefault() {} });\n"
        "  await new Promise((r) => setTimeout(r, 20));\n"
        "  process.stdout.write(JSON.stringify({\n"
        "    cvTarget, previewEvents, cvCleared, mdHref, urls,\n"
        "    finalPath: preview.state?.path, finalTarget: preview.state?.target,\n"
        "    browseTarget: api.browseTarget,\n"
        "  }));\n"
        "})();"
    )
    sc = "/Users/user/.nika/scratch/pr124_review"
    assert out["cvTarget"] == sc
    assert out["previewEvents"] == [["report.html", {"target": sc}]]
    assert out["cvCleared"] == ""
    assert out["mdHref"] == "sub/page.md"
    assert out["finalPath"] == "sub/page.md"
    assert out["finalTarget"] == sc
    assert out["browseTarget"] == ""
    assert any(
        "path=sub/page.md" in u.replace("%2F", "/")
        and ("target=" + sc) in u.replace("%2F", "/")
        for u in out["urls"]
    ), out["urls"]
