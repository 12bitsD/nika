"""Regression tests for Loop Code Review round 2 (workspace UX 100x)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import signal
import socket
import subprocess
from pathlib import Path

import pytest

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node

_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
_STATIC_DIR = Path(__file__).resolve().parents[1] / "src" / "nika" / "web" / "static"
_IMPORT_RE = re.compile(
    r"""(?:import|export)\s+(?:[^'"]*?\s+from\s+)?['"](\./[^'"]+)['"]"""
)


def test_same_named_artifact_prefers_main_and_falls_back_for_worktree_only() -> None:
    """Item 1: main checkout hit wins over a stale worktree copy; wt-only files fall back."""
    out = _run_node(
        f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        f"import {{ TurnView }} from '{_STATIC}turn_view.js';\n"
        "const wt = '/Users/user/.nika/worktrees/demo-abc';\n"
        "const emitted = [];\n"
        "const fetchCalls = [];\n"
        "const api = {\n"
        "  threadKey: 'web:t1', browseTarget: '', setThread() {}, invalidate() {},\n"
        "  touched: async (seq, paths, opts = {}) => {\n"
        "    const inWt = opts.target === wt;\n"
        "    return { files: paths.map((p) => {\n"
        "      if (p === 'README.md') {\n"
        "        // Both roots contain README.md and both report a write event.\n"
        "        return { path: p, exists: true, last_seq: inWt ? 12 : 20, ops: { write: 1, edit: 0 } };\n"
        "      }\n"
        "      if (p === 'docs/wt-only.html') {\n"
        "        return inWt\n"
        "          ? { path: p, exists: true, last_seq: 22, ops: { write: 1, edit: 0 } }\n"
        "          : { path: p, exists: false, last_seq: seq, ops: { write: 0, edit: 0 } };\n"
        "      }\n"
        "      return { path: p, exists: false, last_seq: seq, ops: { write: 0, edit: 0 } };\n"
        "    }) };\n"
        "  },\n"
        "  fetchRaw: async (p, opts = {}) => {\n"
        "    const target = opts.target || '';\n"
        "    fetchCalls.push({ path: p, target });\n"
        "    if (p === 'README.md' && target === '') {\n"
        "      return { ok: true, status: 200, etag: '1', text: '# Main Fresh README' };\n"
        "    }\n"
        "    if (p === 'README.md' && target === wt) {\n"
        "      return { ok: true, status: 200, etag: '2', text: '# Stale Worktree README' };\n"
        "    }\n"
        "    if (p === 'docs/wt-only.html' && target === wt) {\n"
        "      return { ok: true, status: 200, etag: '3', text: '<h1>Worktree Only</h1>' };\n"
        "    }\n"
        "    return { ok: false, status: 404, error: 'file_not_found' };\n"
        "  },\n"
        "};\n"
        "const drawer = new WorkspaceDrawerController(fakeDoc, { innerWidth: 1280 }, { api });\n"
        "drawer.applyWorkspaceMeta({ available: true, workspace: 'demo', worktree: { available: true, path: wt } });\n"
        "const view = new TurnView(fakeDoc, 'task-mix', 'main');\n"
        "drawer.onTurnArtifacts = (taskId, items) => {\n"
        "  emitted.push([taskId, items]);\n"
        "  view.renderArtifacts(items, {\n"
        "    onPreview: (p, opts) => drawer.openPreviewPath(p, opts),\n"
        "  });\n"
        "};\n"
        "drawer.onStepTools({ step: 1, tools: [\n"
        "  { name: 'write', done: true, ws: { op: 'write', path: 'README.md' } },\n"
        "] }, { taskId: 'task-mix', specialist: 'main', seq: 20 });\n"
        "drawer.onStepTools({ step: 2, tools: [\n"
        "  { name: 'write', done: true, ws: { op: 'write', path: 'docs/wt-only.html' } },\n"
        "] }, { taskId: 'task-mix', specialist: 'coder', seq: 22 });\n"
        "await drawer._emitTurnArtifacts('task-mix');\n"
        "const rows = Array.from(view.artifactsEl.children).filter((e) => e.className === 'turn-artifact-row');\n"
        "const buttons = rows.map((r) => r.children[0]);\n"
        "await buttons[0].onclick();\n"
        "const first = { target: drawer.preview.state.target, text: drawer.preview.state.text };\n"
        "await buttons[1].onclick();\n"
        "const second = { target: drawer.preview.state.target, text: drawer.preview.state.text };\n"
        "process.stdout.write(JSON.stringify({\n"
        "  emitted, fetchCalls, first, second, browseTarget: api.browseTarget,\n"
        "  targets: buttons.map((b) => b.getAttribute('data-artifact-target') ?? null),\n"
        "}));"
    )
    wt = "/Users/user/.nika/worktrees/demo-abc"
    assert out["emitted"] == [
        [
            "task-mix",
            [
                {"path": "README.md", "target": ""},
                {"path": "docs/wt-only.html", "target": wt},
            ],
        ]
    ]
    assert out["targets"] == [None, wt]
    assert out["first"]["target"] == ""
    assert "Main Fresh README" in out["first"]["text"]
    assert out["second"]["target"] == wt
    assert "Worktree Only" in out["second"]["text"]
    assert out["fetchCalls"] == [
        {"path": "README.md", "target": ""},
        {"path": "docs/wt-only.html", "target": wt},
    ]
    assert out["browseTarget"] == ""


def test_artifact_normalization_and_single_point_target_query() -> None:
    """Item 3: legacy string artifacts normalize once; target query has one builder."""
    out = _run_node(
        f"import {{ TurnView, normalizeTurnArtifact }} from '{_STATIC}turn_view.js';\n"
        f"import {{ WorkspaceApiClient, resolveBrowseTarget, withTargetQuery }} from '{_STATIC}workspace_api.js';\n"
        "const clicks = [];\n"
        "const view = new TurnView(fakeDoc, 'task-norm', 'main');\n"
        "view.renderArtifacts(['README.md', { path: 'docs/a.html', target: '/wt/card' }, '', null], {\n"
        "  onPreview: (p, opts) => clicks.push(['preview', p, opts]),\n"
        "  onPopout: (p, opts) => clicks.push(['popout', p, opts]),\n"
        "});\n"
        "const rows = Array.from(view.artifactsEl.children).filter((e) => e.className === 'turn-artifact-row');\n"
        "for (const r of rows) { r.children[0].onclick(); r.children[1].onclick(); }\n"
        "const requested = [];\n"
        "const api = new WorkspaceApiClient(async (url) => {\n"
        "  requested.push(String(url));\n"
        "  return { ok: true, status: 200, headers: { get: () => 'e1' }, text: async () => '# hi', json: async () => ({}) };\n"
        "});\n"
        "api.setThread('web:q');\n"
        "api.browseTarget = '/wt/current';\n"
        "const rawDefault = api.rawUrl('README.md');\n"
        "const rawMain = api.rawUrl('README.md', { target: '' });\n"
        "await api.fetchRaw('README.md', { target: '/wt/other' });\n"
        "await api.touched(10, ['README.md'], { target: '' });\n"
        "await api.meta();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  clicks,\n"
        "  norm: [normalizeTurnArtifact('a.md'), normalizeTurnArtifact({ path: 'b.md', target: '/wt' }), normalizeTurnArtifact('  ')],\n"
        "  rawDefault, rawMain, requested,\n"
        "  resolve: [resolveBrowseTarget('', '/wt'), resolveBrowseTarget(undefined, '/wt')],\n"
        "  qsMain: withTargetQuery({ path: 'a.md', target: 'stale' }, { target: '', browseTarget: '/wt' }).toString(),\n"
        "}));"
    )
    assert out["clicks"] == [
        ["preview", "README.md", {"target": ""}],
        ["popout", "README.md", {"target": ""}],
        ["preview", "docs/a.html", {"target": "/wt/card"}],
        ["popout", "docs/a.html", {"target": "/wt/card"}],
    ]
    assert out["norm"] == [
        {"path": "a.md", "target": ""},
        {"path": "b.md", "target": "/wt"},
        None,
    ]
    assert "path=README.md&target=%2Fwt%2Fcurrent" in out["rawDefault"]
    assert "target=" not in out["rawMain"]
    assert "path=README.md&target=%2Fwt%2Fother" in out["requested"][0]
    assert "after_seq=10" in out["requested"][1]
    assert "target=" not in out["requested"][1]
    assert "target=%2Fwt%2Fcurrent" in out["requested"][2]
    assert out["resolve"] == ["", "/wt"]
    assert out["qsMain"] == "path=a.md"


def test_static_module_import_graph_is_acyclic() -> None:
    """Item 4: preview/viewer/drawer share file_kinds.js without circular imports."""
    graph: dict[str, list[str]] = {}
    for js in sorted(_STATIC_DIR.glob("*.js")):
        graph[js.name] = [
            Path(m).name for m in _IMPORT_RE.findall(js.read_text(encoding="utf-8"))
        ]
    visiting: set[str] = set()
    visited: set[str] = set()
    cycles: list[list[str]] = []

    def dfs(node: str, stack: list[str]) -> None:
        if node in visiting:
            cycles.append(stack[stack.index(node) :] + [node])
            return
        if node in visited:
            return
        visiting.add(node)
        for dep in graph.get(node, []):
            dfs(dep, stack + [dep])
        visiting.remove(node)
        visited.add(node)

    for name in graph:
        dfs(name, [name])
    assert cycles == []
    viewer_imports = graph["code_viewer.js"]
    assert "artifact_preview.js" not in viewer_imports
    assert "file_kinds.js" in viewer_imports


@contextlib.asynccontextmanager
async def _live_chrome(tmp_path: Path):
    import httpx
    import uvicorn
    import websockets

    from nika.storage.db import NikaLedger
    from nika.web.auth import SingleUserAuth
    from nika.web.http_app import HttpDaemonDeps, create_http_app
    from tests.test_dashboard import _CdpClient

    site = tmp_path / "site"
    (site / "docs").mkdir(parents=True)
    (site / "docs" / "fig.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="40" height="20">'
        '<text x="2" y="14">FIG</text></svg>',
        encoding="utf-8",
    )
    (site / "docs" / "lesson.md").write_text(
        "# 弹窗一致性\n\n公式 $E=mc^2$\n\n![图](./fig.svg)\n",
        encoding="utf-8",
    )
    (site / "page.html").write_text(
        "<!doctype html><html><body><h1>页面</h1>"
        "<script>window.__ran = true;</script></body></html>",
        encoding="utf-8",
    )
    (site / "pic.png").write_bytes(
        bytes.fromhex(
            "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
            "0000000d49444154789c6360000000020001e221bc330000000049454e44ae426082"
        )
    )
    ledger = NikaLedger(tmp_path / "r2.db")
    await ledger.set_thread_workspace("web:r2", "site")
    app = create_http_app(
        HttpDaemonDeps(
            feishu_adapter=None,  # type: ignore[arg-type]
            auth=SingleUserAuth.from_plaintext("pw"),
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
    proc = await asyncio.to_thread(
        subprocess.Popen,
        [
            _CHROME,
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--remote-debugging-port=0",
            "--user-data-dir=" + str(tmp_path / "chrome-r2"),
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        ver_file = tmp_path / "chrome-r2" / "DevToolsActivePort"
        ws_url = ""
        for _ in range(100):
            if ver_file.exists():
                lines = ver_file.read_text().splitlines()
                if len(lines) >= 2:
                    ws_url = f"ws://127.0.0.1:{lines[0]}{lines[1]}"
                    break
            await asyncio.sleep(0.05)
        assert ws_url
        for _ in range(100):
            if server.started:
                break
            await asyncio.sleep(0.05)
        port_line = ws_url.split("127.0.0.1:", 1)[1].split("/", 1)[0]
        async with httpx.AsyncClient() as hc:
            tabs = (
                await hc.get(f"http://127.0.0.1:{port_line}/json/list")
            ).json()
        page_ws = next(
            t["webSocketDebuggerUrl"] for t in tabs if t.get("type") == "page"
        )
        async with websockets.connect(page_ws, max_size=32 * 1024 * 1024) as ws:
            cdp = _CdpClient(ws)
            await cdp.cmd("Page.enable")
            await cdp.cmd(
                "Page.navigate", {"url": f"http://127.0.0.1:{port}/#web%3Ar2"}
            )
            await cdp.wait_for("document.readyState === 'complete'")
            await cdp.eval(
                "(async () => { await fetch('/auth/login', { method: 'POST',"
                " headers: {'Content-Type':'application/json'},"
                " body: JSON.stringify({password:'pw'}) }); return true; })()"
            )
            await cdp.cmd("Page.reload")
            await cdp.wait_for("document.readyState === 'complete'")
            yield cdp
    finally:
        server.should_exit = True
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        await asyncio.to_thread(proc.wait, timeout=5)
        await asyncio.wait_for(serve_task, timeout=5)
        await ledger.close()


@pytest.mark.skipif(not Path(_CHROME).exists(), reason="headless Chrome unavailable")
@pytest.mark.asyncio
async def test_sidebar_draft_actions_focus_composer_input(tmp_path: Path) -> None:
    """Items 2 & 4: clicking sidebar draft actions inserts text and focuses the composer."""
    async with _live_chrome(tmp_path) as cdp:
        res = await cdp.eval(
            r"""(async () => {
              const { ComposerController } = await import('/static/composer.js');
              const { WorkspaceDrawerController } = await import('/static/workspace_drawer.js');
              const { WorkspaceApiClient } = await import('/static/workspace_api.js');
              const host = document.createElement('div');
              const local = new Map();
              const origGet = document.getElementById.bind(document);
              const composerIds = ['msgInput', 'blockCursor', 'attBar', 'specSel', 'mSpecSel',
                'wsBtn', 'wsInput', 'mWsInput', 'fileInput', 'sendModeToggle'];
              for (const id of composerIds) {
                const tag = id === 'msgInput' ? 'textarea' : (id.startsWith('mSpec') || id === 'specSel' ? 'select' : 'div');
                const el = document.createElement(tag);
                el.id = 'r2-' + id;
                host.appendChild(el);
                local.set(id, el);
              }
              for (const id of ['wsDrawer', 'wsFileTree', 'wsCodeViewer', 'wsArtifactPreview', 'wsPaneChanges']) {
                const el = document.createElement('div');
                el.id = 'r2-' + id;
                if (id !== 'wsPaneChanges') { el.classList.add('hidden'); }
                host.appendChild(el);
                local.set(id, el);
              }
              document.body.appendChild(host);
              document.getElementById = (id) => local.get(id) || origGet(id);
              const composer = new ComposerController(document, { onSlashInput() {} });
              const api = new WorkspaceApiClient(window.fetch.bind(window));
              api.setThread('web:r2');
              const drawer = new WorkspaceDrawerController(document, window, { api, composer });
              document.getElementById = origGet;
              composer.setInputValue('已有草稿');
              composer.input.selectionStart = composer.input.selectionEnd = composer.input.value.length;

              const scope = 'web:r2\0';
              drawer.annotations.set(scope, {
                id: 'ann-1', path: 'src/a.py', line: 10, side: 'new', code: 'x = 1', comment: '改为常量',
              });
              drawer.changes.render();
              const sendBtn = local.get('wsPaneChanges').querySelector('[data-ann-send-all]');
              sendBtn.focus();
              const focusedBefore = document.activeElement === sendBtn;
              sendBtn.click();
              const afterSummary = {
                focusedInput: document.activeElement === composer.input,
                value: composer.input.value,
              };

              drawer.openRollbackConfirm('src/a.py');
              const okBtn = drawer.rollbackOverlay.querySelector('#wsRollbackConfirmBtn');
              okBtn.focus();
              okBtn.click();
              const afterRollback = {
                focusedInput: document.activeElement === composer.input,
                hasRollback: composer.input.value.includes('回滚到 HEAD'),
              };
              host.remove();
              return { hasAppendDraft: typeof composer.appendDraft, focusedBefore, afterSummary, afterRollback };
            })().catch((err) => ({ error: String((err && err.stack) || err) }))"""
        )
    assert "error" not in res, res.get("error")
    assert res["hasAppendDraft"] == "undefined"
    assert res["focusedBefore"] is True
    assert res["afterSummary"]["focusedInput"] is True
    assert "改为常量" in res["afterSummary"]["value"]
    assert res["afterSummary"]["value"].startswith("已有草稿")
    assert res["afterRollback"]["focusedInput"] is True
    assert res["afterRollback"]["hasRollback"] is True


@pytest.mark.skipif(not Path(_CHROME).exists(), reason="headless Chrome unavailable")
@pytest.mark.asyncio
async def test_popout_path_and_open_popout_share_rendered_content(tmp_path: Path) -> None:
    """Item 4: openPopoutPath and openPopout produce identical sandboxed output per kind."""
    async with _live_chrome(tmp_path) as cdp:
        res = await cdp.eval(
            r"""(async () => {
              const { ArtifactPreviewController } = await import('/static/artifact_preview.js');
              const { WorkspaceApiClient } = await import('/static/workspace_api.js');
              const api = new WorkspaceApiClient(window.fetch.bind(window));
              api.setThread('web:r2');
              const pv = new ArtifactPreviewController(document, document.createElement('div'), { api });
              const origOpen = window.open;
              let lastUrl = '';
              window.open = (url) => { lastUrl = url; return { close() {} }; };
              const capture = async () => {
                const shell = await (await fetch(lastUrl)).text();
                const doc = new DOMParser().parseFromString(shell, 'text/html');
                const frame = doc.querySelector('iframe');
                return { sandbox: frame.getAttribute('sandbox'), inner: frame.getAttribute('srcdoc') };
              };
              const out = {};
              for (const [path, allow] of [['docs/lesson.md', false], ['page.html', false], ['page.html', true], ['pic.png', false]]) {
                const key = path + (allow ? '#js' : '');
                await pv.openPopoutPath(path, { allowScripts: allow });
                const byPath = await capture();
                await pv.openPath(path);
                if (allow) { pv.setAllowScripts?.(true); pv.state.allowScripts = true; }
                await pv.openPopout();
                const byState = await capture();
                out[key] = { same: byPath.sandbox === byState.sandbox && byPath.inner === byState.inner, byPath };
              }
              window.open = origOpen;
              return out;
            })()"""
        )
    for key, entry in res.items():
        assert entry["same"] is True, key
    md_inner = res["docs/lesson.md"]["byPath"]["inner"]
    assert '<span class="katex">' in md_inner
    assert 'src="data:image/svg+xml;base64,' in md_inner
    assert res["docs/lesson.md"]["byPath"]["sandbox"] == ""
    assert res["page.html"]["byPath"]["sandbox"] == ""
    assert "allow-scripts" in res["page.html#js"]["byPath"]["sandbox"]
    assert "data:image/png;base64," in res["pic.png"]["byPath"]["inner"]
