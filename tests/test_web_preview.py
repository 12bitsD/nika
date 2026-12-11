"""Node module contract tests for artifact preview, sandbox HTML, and resize."""

from __future__ import annotations

from support import STATIC_URI as _STATIC
from support import run_web_module as _run_node

_DRAWER_SHIM = r"""
FakeEl.prototype.removeAttribute = function(k) { delete this.attrs[k]; delete this[k]; };
function setupDrawer({ width = 1920, fetchRaw } = {}) {
  const body = fakeDoc.createElement('div');
  body.className = 'studio-body';
  const main = fakeDoc.createElement('div');
  main.className = 'studio-main';
  main.style = {
    vars: {},
    setProperty(k, v) { this.vars[k] = v; },
    removeProperty(k) { delete this.vars[k]; },
  };
  fakeDoc.body = fakeDoc.createElement('body');
  fakeDoc.querySelector = (sel) =>
    sel === '.studio-body' ? body : sel === '.studio-main' ? main : null;
  fakeDoc.getElementById('wsRollbackOverlay').classList.add('hidden');
  fakeDoc.getElementById('wsPreviewPlaceholder').classList.remove('hidden');
  const winListeners = {};
  const win = {
    innerWidth: width,
    addEventListener(t, fn) { winListeners[t] = fn; },
    removeEventListener(t) { delete winListeners[t]; },
  };
  let rawCalls = 0;
  const api = {
    threadKey: 'web:t1',
    setThread(tk) { this.threadKey = String(tk || ''); },
    invalidate() {},
    meta: async () => ({ available: true }),
    tree: async () => ({ entries: [] }),
    file: async () => { rawCalls += 1; return { lines: [] }; },
    gitStatus: async () => ({ available: true, is_repo: false, files: [] }),
    touched: async () => ({ files: [] }),
    gitLog: async () => ({ commits: [] }),
    rawUrl: (p) => '/api/threads/web:t1/workspace/raw?path=' + encodeURIComponent(p),
    fetchRaw: fetchRaw || (async () => {
      rawCalls += 1;
      return { ok: true, status: 200, text: '<h1>ok</h1>', etag: 'e1' };
    }),
  };
  return { body, main, win, winListeners, api, getRawCalls: () => rawCalls };
}
function findAll(el, pred, out = []) {
  if (pred(el)) out.push(el);
  for (const c of el.children || []) findAll(c, pred, out);
  return out;
}
"""


def test_n1_sandboxed_html_csp_prefix_and_popout_shell() -> None:
    out = _run_node(
        f"import {{ buildSandboxedHtml, buildPopoutShellHtml }}\n"
        f"  from '{_STATIC}artifact_preview.js';\n"
        "const p3 = '<img src=\"https://evil.example/beacon\">';\n"
        "const p6 = '<!doctype html><html><head><base href=\"https://evil.example/\">' +\n"
        "  '<meta http-equiv=\"Content-Security-Policy\" content=\"default-src *\">' +\n"
        "  '<meta http-equiv=content-security-policy content=\"script-src *\">' +\n"
        "  '</head><body><form action=\"https://evil.example\"></form></body></html>';\n"
        "const p7 = '<base href=\"https://evil.example/\"><img src=\"/api/status\">';\n"
        "const off = [p3, p6, p7].map((s) => buildSandboxedHtml(s, { allowScripts: false }));\n"
        "const on = buildSandboxedHtml(p6, { allowScripts: true });\n"
        "const shell = buildPopoutShellHtml({ srcdoc: on, allowScripts: true, title: '<x>' });\n"
        "const shellOff = buildPopoutShellHtml({ srcdoc: off[0], allowScripts: false });\n"
        "process.stdout.write(JSON.stringify({ off, on, shell, shellOff }));"
    )
    prefix = '<!doctype html><meta http-equiv="Content-Security-Policy"'
    for html in out["off"]:
        assert html.startswith(prefix), html[:80]
        csp_end = html.index('">')
        csp = html[len(prefix) + 1 : csp_end]
        assert "default-src &#39;none&#39;" in csp
        assert "connect-src &#39;none&#39;" in csp
        assert "frame-src &#39;none&#39;" in csp
        assert "base-uri &#39;none&#39;" in csp
        assert "form-action &#39;none&#39;" in csp
        assert "script-src" not in csp
        if "<base" in html:
            assert html.index("Content-Security-Policy") < html.index("<base")
        # Attacker CSP metas stripped; exactly one CSP meta remains
        assert html.lower().count('http-equiv="content-security-policy"') == 1
        assert "default-src *" not in html
    on = out["on"]
    assert on.startswith(prefix)
    assert "script-src &#39;unsafe-inline&#39;" in on
    csp_head = on[: on.index('">')]
    assert "http:" not in csp_head and "https:" not in csp_head
    assert "&#39;self&#39;" not in csp_head
    shell = out["shell"]
    assert shell.startswith("<!doctype html><html><head>" + prefix[15:])
    head = shell[: shell.index("</head>")]
    assert "script-src &#39;unsafe-inline&#39;" in head
    assert "default-src &#39;none&#39;" in head
    assert "connect-src &#39;none&#39;" in head
    assert "frame-src &#39;self&#39; blob:" in head
    assert "http:" not in head and "https:" not in head
    assert "<script" not in shell
    assert "allow-same-origin" not in shell
    assert '<iframe sandbox="allow-scripts" referrerpolicy="no-referrer" srcdoc="&lt;!doctype html&gt;' in shell
    assert '<iframe sandbox="" referrerpolicy="no-referrer"' in out["shellOff"]


def test_n2_sandbox_attribute_toggle_rebuilds_single_iframe() -> None:
    out = _run_node(
        _DRAWER_SHIM
        + f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        + """
const env = setupDrawer();
const drawer = new WorkspaceDrawerController(fakeDoc, env.win, { api: env.api });
await drawer.openPreviewPath('a.html');
const root = fakeDoc.getElementById('wsArtifactPreview');
const f1 = findAll(root, (e) => e.tagName === 'IFRAME');
const first = f1[0];
drawer.preview.toggleScripts();
const f2 = findAll(root, (e) => e.tagName === 'IFRAME');
const second = f2[0];
const onSandbox = second.getAttribute('sandbox');
const onCsp = second.getAttribute('srcdoc').slice(0, 520);
drawer.preview.toggleScripts();
const f3 = findAll(root, (e) => e.tagName === 'IFRAME');
const third = f3[0];
const offCsp = third.getAttribute('srcdoc').slice(0, 520);
drawer._activateTab('files');
const suspended = findAll(root, (e) => e.tagName === 'IFRAME').length;
process.stdout.write(JSON.stringify({
  offSandbox: first.getAttribute('sandbox'),
  ref: first.getAttribute('referrerpolicy'),
  onSandbox, onCsp,
  distinct: first !== second && second !== third,
  backOff: third.getAttribute('sandbox'),
  offHasScriptSrc: offCsp.includes('script-src'),
  counts: [f1.length, f2.length, f3.length],
  suspended,
}));
"""
    )
    assert out["offSandbox"] == ""
    assert out["onSandbox"] == "allow-scripts"
    assert out["backOff"] == ""
    assert out["ref"] == "no-referrer"
    assert "script-src &#39;unsafe-inline&#39;" in out["onCsp"]
    assert out["offHasScriptSrc"] is False
    assert out["distinct"] is True
    assert out["counts"] == [1, 1, 1]
    assert out["suspended"] == 0


def test_n3_svg_mermaid_markdown_routing_and_link_hardening() -> None:
    out = _run_node(
        _DRAWER_SHIM
        + f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        + """
const opened = [];
const env = setupDrawer({
  fetchRaw: async (p) => {
    if (p.endsWith('.svg')) {
      return { ok: true, status: 200, etag: '1', text: '<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><circle r="5"/></svg>' };
    }
    if (p.endsWith('.mmd')) {
      return { ok: true, status: 200, etag: '1', text: 'graph TD; A["<img src=x onerror=alert(1)>"] --> B' };
    }
    return { ok: true, status: 200, etag: '1', text: '# Hi <script>alert(1)</script>' };
  },
});
const drawer = new WorkspaceDrawerController(fakeDoc, env.win, { api: env.api });
drawer.preview.onOpenPreviewPath = (p) => opened.push(p);
const root = fakeDoc.getElementById('wsArtifactPreview');

await drawer.openPreviewPath('docs/evil.svg');
const svgImgs = findAll(root, (e) => e.tagName === 'IMG');
const svgInline = findAll(root, (e) => e.tagName === 'SVG' && e.attrs.onload);

drawer.openSnippet({ name: 'xxe.svg', lang: 'svg', text: '<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><svg><text>&xxe;</text></svg>' });
const xxeImgs = findAll(root, (e) => e.tagName === 'IMG').length;
const xxeBanner = drawer.preview.bannerText.textContent;
const xxeCode = findAll(root, (e) => e.classList.contains('cv-code')).map((c) => c.textContent).join('');

await drawer.openPreviewPath('docs/flow.mmd');
const mmdFrames = findAll(root, (e) => e.tagName === 'IFRAME' || e.tagName === 'IMG').length;
const mmdCode = findAll(root, (e) => e.classList.contains('cv-code')).map((c) => c.textContent).join('');
drawer.preview.setView('rendered');
const mmdView = drawer.preview.state.view;

await drawer.openPreviewPath('docs/README.md');
const mdBox = findAll(root, (e) => e.classList.contains('ap-md'))[0];
const mdHtml = mdBox.innerHTML;

// Simulate sanitized DOM children to verify link/img hardening rules.
const mkLink = (href) => {
  const a = fakeDoc.createElement('a');
  a.setAttribute('href', href);
  a.textContent = href;
  mdBox.appendChild(a);
  return a;
};
const ext = mkLink('https://example.com');
const relApi = mkLink('/api/threads');
const jsLink = mkLink('javascript:alert(1)');
const relMd = mkLink('./other.md');
const escapeMd = mkLink('../../../etc/passwd.md');
const mkImg = (src) => {
  const i = fakeDoc.createElement('img');
  i.setAttribute('src', src);
  mdBox.appendChild(i);
  return i;
};
const relImg = mkImg('./assets/pic.png');
const badImg = mkImg('data:text/html;base64,PHNjcmlwdD4=');
drawer.preview._hardenMarkdown(mdBox);
let prevented = false;
root.listeners.click({ target: relMd, preventDefault() { prevented = true; } });
let apiPrevented = false;
root.listeners.click({ target: relApi, preventDefault() { apiPrevented = true; } });

process.stdout.write(JSON.stringify({
  svgCount: svgImgs.length,
  svgSrc: svgImgs[0]?.getAttribute('src') || svgImgs[0]?.src || '',
  svgRef: svgImgs[0]?.getAttribute('referrerpolicy'),
  svgInline: svgInline.length,
  xxeImgs, xxeBanner, xxeHasEntity: xxeCode.includes('<!ENTITY'),
  mmdFrames, mmdView, mmdEscaped: mmdCode.includes('<img src=x onerror=alert(1)>'),
  mdHasScript: mdHtml.includes('<script>'),
  mdEscapedScript: mdHtml.includes('&lt;script&gt;'),
  extTarget: ext.getAttribute('target'), extRel: ext.getAttribute('rel'),
  apiHref: relApi.getAttribute('href'), jsHref: jsLink.getAttribute('href'),
  relImgSrc: relImg.getAttribute('src'), relImgRef: relImg.getAttribute('referrerpolicy'),
  badImgSrc: badImg.getAttribute('src'),
  escapeMdLink: escapeMd.getAttribute('data-ap-md-link'),
  opened, prevented, apiPrevented,
}));
"""
    )
    assert out["svgCount"] == 1
    assert out["svgSrc"].startswith("data:image/svg+xml;base64,")
    assert out["svgRef"] == "no-referrer"
    assert out["svgInline"] == 0
    assert out["xxeImgs"] == 0
    assert "源码" in out["xxeBanner"]
    assert out["xxeHasEntity"] is True
    assert out["mmdFrames"] == 0
    assert out["mmdView"] == "source"
    assert out["mmdEscaped"] is True
    assert out["mdHasScript"] is False
    assert out["mdEscapedScript"] is True
    assert out["extTarget"] == "_blank"
    assert out["extRel"] == "noopener noreferrer"
    assert out["apiHref"] is None
    assert out["jsHref"] is None
    assert out["relImgSrc"].endswith("path=docs%2Fassets%2Fpic.png")
    assert out["relImgRef"] == "no-referrer"
    assert out["badImgSrc"] is None
    assert out["escapeMdLink"] is None
    assert out["opened"] == ["docs/other.md"]
    assert out["prevented"] is True
    assert out["apiPrevented"] is True


def test_n4_filename_xss_and_download_name_sanitization() -> None:
    out = _run_node(
        _DRAWER_SHIM
        + f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        + f"import {{ sanitizeDownloadName }} from '{_STATIC}artifact_preview.js';\n"
        + """
const env = setupDrawer();
const drawer = new WorkspaceDrawerController(fakeDoc, env.win, { api: env.api });
const evil = '\"><img src=x onerror=window.__fnXss=1>.html';
await drawer.openPreviewPath('dir/' + evil);
const pathEl = drawer.preview.pathEl;
const clicked = [];
fakeDoc.body.appendChild = (el) => { if (el.tagName === 'A') clicked.push(el); };
const origCreate = URL.createObjectURL;
const origRevoke = URL.revokeObjectURL;
URL.createObjectURL = () => 'blob:mock-1';
URL.revokeObjectURL = () => {};
await drawer.preview._download();
URL.createObjectURL = origCreate;
URL.revokeObjectURL = origRevoke;
const injected = findAll(fakeDoc.getElementById('wsArtifactPreview'), (e) => e.tagName === 'IMG').length;
process.stdout.write(JSON.stringify({
  text: pathEl.textContent,
  html: pathEl.innerHTML,
  injected,
  download: clicked[0]?.getAttribute('download') || '',
  sanitized: sanitizeDownloadName("../../a/" + String.fromCharCode(34, 60, 62, 92, 58, 39) + "x" + "b".repeat(150) + ".png"),
}));
"""
    )
    assert '"><img src=x onerror=window.__fnXss=1>.html' in out["text"]
    assert out["html"] == ""
    assert out["injected"] == 0
    dl = out["download"]
    assert dl.endswith(".html")
    assert not any(c in dl for c in ('/', "\\", '"', "<", ">"))
    san = out["sanitized"]
    assert len(san) <= 120
    assert not any(c in san for c in ('/', "\\", '"', "'", "<", ">", ":"))
    assert ".." not in san


def test_n5_snapshot_buffer_lru_and_byte_caps() -> None:
    out = _run_node(
        f"import {{ SnapshotBuffer }} from '{_STATIC}artifact_preview.js';\n"
        "const buf = new SnapshotBuffer();\n"
        "const chunk = 'x'.repeat(512 * 1024);\n"
        "for (let i = 0; i < 25; i++) {\n"
        "  buf.push('a.html', chunk + String(i), { at: 1000 + i });\n"
        "}\n"
        "const aLen = buf.list('a.html').length;\n"
        "const aBytes = buf.entries.get('a.html').bytes;\n"
        "// Dedup identical content\n"
        "const before = buf.list('a.html').length;\n"
        "buf.push('a.html', chunk + '24');\n"
        "const afterDup = buf.list('a.html').length;\n"
        "// 12 artifacts with 2 versions each (1 MiB each) -> global LRU <= 8 MiB & <= 8 artifacts\n"
        "for (let a = 0; a < 12; a++) {\n"
        "  buf.push('f' + a + '.md', chunk + 'v1-' + a);\n"
        "  buf.push('f' + a + '.md', chunk + 'v2-' + a);\n"
        "}\n"
        "// Oversized >2 MiB single entry rejected\n"
        "const big = buf.push('big.html', 'y'.repeat(2 * 1024 * 1024 + 1));\n"
        "const oldest = buf.list('a.html').map((v) => v.id);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  aLen, aBytes, before, afterDup,\n"
        "  artifacts: buf.entries.size, totalBytes: buf.totalBytes,\n"
        "  hasFirstArtifact: buf.entries.has('f0.md'),\n"
        "  hasLastArtifact: buf.entries.has('f11.md'),\n"
        "  bigRejected: big === null, oldestKeptCount: oldest.length,\n"
        "}));"
    )
    assert out["aLen"] == 10
    assert out["aBytes"] <= 8 * 1024 * 1024
    assert out["before"] == out["afterDup"]
    assert out["artifacts"] <= 8
    assert out["totalBytes"] <= 8 * 1024 * 1024
    assert out["hasFirstArtifact"] is False
    assert out["hasLastArtifact"] is True
    assert out["bigRejected"] is True
    assert out["oldestKeptCount"] == 0  # evicted from global LRU


def test_n6_blob_urls_revoked_on_switch_and_logout() -> None:
    out = _run_node(
        _DRAWER_SHIM
        + f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        + """
const active = new Set();
let created = 0;
URL.createObjectURL = () => { const u = 'blob:test-' + (++created); active.add(u); return u; };
URL.revokeObjectURL = (u) => { active.delete(u); };
globalThis.window = { open: () => ({}) };
const env = setupDrawer({
  fetchRaw: async (p) => ({ ok: true, status: 200, etag: p, text: '<h1>' + p + '</h1>' }),
});
const drawer = new WorkspaceDrawerController(fakeDoc, env.win, { api: env.api });
let maxActive = 0;
for (let i = 0; i < 50; i++) {
  await drawer.openPreviewPath('art' + i + '.html');
  for (let v = 0; v < 5; v++) {
    await drawer.preview.refreshActive({ force: true });
  }
  if (i % 10 === 0) {
    await drawer.preview.openPopout();
  }
  maxActive = Math.max(maxActive, active.size, drawer.preview._blobUrls.size);
}
const frames = findAll(fakeDoc.getElementById('wsArtifactPreview'), (e) => e.tagName === 'IFRAME').length;
const beforeLogout = active.size;
drawer.setThread('web:t2');
const afterSwitch = active.size;
await drawer.openPreviewPath('new.html');
await drawer.preview.openPopout();
drawer.resetForLogout();
process.stdout.write(JSON.stringify({
  maxActive, beforeLogout, afterSwitch, afterLogout: active.size,
  frames, artifacts: drawer.preview.snapshots.entries.size,
}));
"""
    )
    assert out["maxActive"] <= 2
    assert out["afterSwitch"] == 0
    assert out["afterLogout"] == 0
    assert out["frames"] <= 1
    assert out["artifacts"] == 0


def test_n7_slow_response_generation_race_and_thread_switch() -> None:
    out = _run_node(
        _DRAWER_SHIM
        + f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        + """
const pending = new Map();
const env = setupDrawer({
  fetchRaw: (p) => new Promise((resolve) => { pending.set(p, resolve); }),
});
const drawer = new WorkspaceDrawerController(fakeDoc, env.win, { api: env.api });
const p1 = drawer.openPreviewPath('v1.html');
const p2 = drawer.openPreviewPath('v2.html');
pending.get('v2.html')({ ok: true, status: 200, etag: '2', text: '<h1>V2</h1>' });
await p2;
pending.get('v1.html')({ ok: true, status: 200, etag: '1', text: '<h1>V1</h1>' });
await p1;
const afterRace = findAll(fakeDoc.getElementById('wsArtifactPreview'), (e) => e.tagName === 'IFRAME')[0].getAttribute('srcdoc');

const p3 = drawer.openPreviewPath('t1-late.html');
drawer.setThread('web:t2');
pending.get('t1-late.html')({ ok: true, status: 200, etag: '3', text: '<h1>LEAK</h1>' });
await p3;
const framesAfterSwitch = findAll(fakeDoc.getElementById('wsArtifactPreview'), (e) => e.tagName === 'IFRAME').length;
process.stdout.write(JSON.stringify({
  hasV2: afterRace.includes('<h1>V2</h1>'),
  hasV1: afterRace.includes('<h1>V1</h1>'),
  framesAfterSwitch,
  kind: drawer.preview.kind,
}));
"""
    )
    assert out["hasV2"] is True
    assert out["hasV1"] is False
    assert out["framesAfterSwitch"] == 0
    assert out["kind"] == "empty"


def test_n8_resize_clamp_cleanup_and_persistence() -> None:
    out = _run_node(
        _DRAWER_SHIM
        + f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        + """
const store = {};
let writes = 0;
globalThis.localStorage = {
  getItem: (k) => store[k] ?? null,
  setItem: (k, v) => { writes += 1; store[k] = String(v); },
};
const env = setupDrawer({ width: 1920 });
const drawer = new WorkspaceDrawerController(fakeDoc, env.win, { api: env.api });
const resizer = fakeDoc.getElementById('wsDrawerResizer');
let captured = null;
resizer.setPointerCapture = (id) => { captured = id; };
resizer.hasPointerCapture = () => true;
resizer.releasePointerCapture = () => { captured = null; };

const initialW = drawer.currentDrawerWidth();
resizer.listeners.pointerdown({ button: 0, pointerId: 7, clientX: 1600, preventDefault() {} });
const draggingClass = fakeDoc.body.classList.contains('ws-resizing');
env.winListeners.pointermove({ pointerId: 7, clientX: -500 });
await new Promise((r) => setTimeout(r, 25));
const wideW = drawer.currentDrawerWidth();
const writesDuringDrag = writes;
env.winListeners.pointermove({ pointerId: 7, clientX: 99999 });
await new Promise((r) => setTimeout(r, 25));
const narrowW = drawer.currentDrawerWidth();
env.winListeners.pointerup({ pointerId: 7 });
const writesAfterUp = writes;
const cleanedUp = !fakeDoc.body.classList.contains('ws-resizing');
const persisted = store['nika-ws-drawer-width'];
const wAfterUp = drawer.currentDrawerWidth();
env.winListeners.pointermove({ pointerId: 7, clientX: -500 });
await new Promise((r) => setTimeout(r, 25));
const unchangedAfterUp = drawer.currentDrawerWidth() === wAfterUp;

// pointercancel also cleans up
resizer.listeners.pointerdown({ button: 0, pointerId: 8, clientX: 1500, preventDefault() {} });
env.winListeners.pointermove({ pointerId: 8, clientX: 1300 });
await new Promise((r) => setTimeout(r, 25));
env.winListeners.pointercancel({ pointerId: 8 });
const cancelClean = !fakeDoc.body.classList.contains('ws-resizing') && drawer._resizeState === null;

// Narrow viewport ignores drag
env.win.innerWidth = 900;
drawer._onWindowResize();
resizer.listeners.pointerdown({ button: 0, pointerId: 9, clientX: 800, preventDefault() {} });
const narrowIgnored = drawer._resizeState === null;

// Keyboard + double-click reset on wide
env.win.innerWidth = 1920;
drawer.openTab('preview');
resizer.listeners.keydown({ key: 'ArrowLeft', shiftKey: false, preventDefault() {} });
const keyW = drawer.currentDrawerWidth();
resizer.listeners.dblclick();
const resetW = drawer.currentDrawerWidth();
process.stdout.write(JSON.stringify({
  initialW, draggingClass, wideW, narrowW, captured,
  writesDuringDrag, writesAfterUp, cleanedUp, persisted,
  unchangedAfterUp, cancelClean, narrowIgnored, keyW, resetW,
}));
"""
    )
    assert out["initialW"] == 320
    assert out["draggingClass"] is True
    assert out["wideW"] == 960  # clamped to min(960, 1920-480)
    assert out["narrowW"] == 320
    assert out["writesDuringDrag"] == 0
    assert out["writesAfterUp"] == 1
    assert out["persisted"] == "320"
    assert out["cleanedUp"] is True
    assert out["unchangedAfterUp"] is True
    assert out["cancelClean"] is True
    assert out["narrowIgnored"] is True
    assert out["keyW"] > 320
    assert out["resetW"] == 320


def test_n9_steady_state_zero_network_and_write_tool_hook() -> None:
    out = _run_node(
        _DRAWER_SHIM
        + f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        + f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        + """
const env = setupDrawer({ width: 1920 });
const drawer = new WorkspaceDrawerController(fakeDoc, env.win, { api: env.api });
// Inactive preview tab -> zero workspace requests on turn activity
drawer._activateTab('prompts');
await new Promise((r) => setTimeout(r, 10));
const baseCalls = env.getRawCalls();
drawer.onTurnActivity();
await new Promise((r) => setTimeout(r, 3200));
const inactiveCalls = env.getRawCalls() - baseCalls;

// FeedView onStep only fires onToolActivity for completed mutating tools
let toolHooks = 0;
const feed = makeFeedView(FeedView, { onToolActivity: () => { toolHooks += 1; } });
const mkStep = (tools) => feed.onStep({
  kind: 'step', task_id: 't1', specialist: 'main', session_id: 's1', seq: 1,
  payload: { step: 1, tools },
});
mkStep([{ name: 'write', done: false }]);
mkStep([{ name: 'bash', done: true }]);
mkStep([{ name: 'grep', done: true }]);
const readOnlyHooks = toolHooks;
mkStep([{ name: 'edit', done: true }]);
const writeHooks = toolHooks;

// Image path opens preview tab directly without hitting /workspace/file 415
await drawer.openFile('assets/chart.png');
const tabAfterImg = drawer.activeTab;
const imgSrc = findAll(fakeDoc.getElementById('wsArtifactPreview'), (e) => e.tagName === 'IMG')[0]?.src || '';
process.stdout.write(JSON.stringify({ inactiveCalls, readOnlyHooks, writeHooks, tabAfterImg, imgSrc }));
"""
    )
    assert out["inactiveCalls"] == 0
    assert out["readOnlyHooks"] == 0
    assert out["writeHooks"] == 1
    assert out["tabAfterImg"] == "preview"
    assert "chart.png" in out["imgSrc"]


def test_inline_code_preview_srcdoc_has_csp_and_routes_artifacts() -> None:
    out = _run_node(
        f"import {{ CodePreviewController }} from '{_STATIC}code_preview.js';\n"
        "const root = fakeDoc.createElement('div');\n"
        "const targets = [];\n"
        "const cp = new CodePreviewController(fakeDoc, root, {\n"
        "  onOpenInDrawer: (t) => targets.push(t),\n"
        "});\n"
        "const mkBlock = (rawLang, normLang, code) => {\n"
        "  const b = fakeDoc.createElement('div');\n"
        "  b.className = 'code-block';\n"
        "  b.setAttribute('data-lang', normLang);\n"
        "  const head = fakeDoc.createElement('div');\n"
        "  const langEl = fakeDoc.createElement('span');\n"
        "  langEl.className = 'code-lang';\n"
        "  langEl.textContent = rawLang;\n"
        "  head.appendChild(langEl);\n"
        "  const c = fakeDoc.createElement('code');\n"
        "  c.textContent = code;\n"
        "  b.append(head, c);\n"
        "  root.appendChild(b);\n"
        "  return b;\n"
        "};\n"
        "const htmlBlock = mkBlock('html', 'xml', '<!doctype html><img src=\"https://evil.example/x\">');\n"
        "const prevBtn = fakeDoc.createElement('button');\n"
        "prevBtn.setAttribute('data-code-preview', '');\n"
        "htmlBlock.appendChild(prevBtn);\n"
        "cp.onClick({ target: prevBtn });\n"
        "const frame = htmlBlock.children.find((c) => c.tagName === 'IFRAME');\n"
        "const svgBlock = mkBlock('svg', 'plaintext', '<!-- assets/icon.svg -->\\n<svg/>');\n"
        "const openBtn = fakeDoc.createElement('button');\n"
        "openBtn.setAttribute('data-code-open', '');\n"
        "svgBlock.appendChild(openBtn);\n"
        "cp.onClick({ target: openBtn });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  srcdoc: frame.getAttribute('srcdoc'),\n"
        "  sandbox: frame.getAttribute('sandbox'),\n"
        "  targets,\n"
        "}));"
    )
    assert out["srcdoc"].startswith(
        '<!doctype html><meta http-equiv="Content-Security-Policy"'
    )
    assert out["sandbox"] == ""
    assert out["targets"] == [
        {"path": "assets/icon.svg", "lang": "svg", "preferPreview": True}
    ]
