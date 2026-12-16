"""Regression tests for Loop Code Review round 1 (workspace UX 100x)."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
from contextlib import suppress
from pathlib import Path

import pytest

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node

_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def test_turn_artifacts_probe_card_worktree_and_open_with_target() -> None:
    """Item 1: worktree-written HTML surfaces while browsing main and opens the copy."""
    out = _run_node(
        f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        f"import {{ TurnView }} from '{_STATIC}turn_view.js';\n"
        "const touchedCalls = [];\n"
        "const fetchCalls = [];\n"
        "const emitted = [];\n"
        "const wt = '/Users/user/.nika/worktrees/demo-abc';\n"
        "const api = {\n"
        "  threadKey: 'web:t1', browseTarget: '', setThread() {}, invalidate() {},\n"
        "  meta: async () => ({ available: true, workspace: 'demo', worktree: { available: true, path: wt } }),\n"
        "  touched: async (seq, paths, opts = {}) => {\n"
        "    touchedCalls.push({ seq, paths, target: opts.target || '' });\n"
        "    const inWt = opts.target === wt;\n"
        "    return { files: paths.map((p) => ({\n"
        "      path: p, exists: inWt, last_seq: 20, ops: { write: 1, edit: 0 },\n"
        "    })) };\n"
        "  },\n"
        "  fetchRaw: async (p, opts = {}) => {\n"
        "    fetchCalls.push({ path: p, target: opts.target ?? null });\n"
        "    if (opts.target !== wt) return { ok: false, status: 404, error: 'file_not_found' };\n"
        "    return { ok: true, status: 200, etag: '1', text: '<h1>Worktree Report</h1>' };\n"
        "  },\n"
        "};\n"
        "const drawer = new WorkspaceDrawerController(fakeDoc, { innerWidth: 1280 }, { api });\n"
        "drawer.applyWorkspaceMeta({ available: true, workspace: 'demo', worktree: { available: true, path: wt } });\n"
        "const view = new TurnView(fakeDoc, fakeDoc.createElement('div'), 't1', {});\n"
        "let previewArgs = null;\n"
        "drawer.onTurnArtifacts = (taskId, items) => {\n"
        "  emitted.push([taskId, items]);\n"
        "  view.renderArtifacts(items, {\n"
        "    onPreview: (p, opts) => { previewArgs = [p, opts]; return drawer.openPreviewPath(p, opts); },\n"
        "  });\n"
        "};\n"
        "drawer.onStepTools({ step: 1, tools: [\n"
        "  { name: 'write', done: true, ws: { op: 'write', path: 'docs/report.html' } },\n"
        "] }, { taskId: 'task-wt', specialist: 'coder', seq: 20 });\n"
        "await drawer._emitTurnArtifacts('task-wt');\n"
        "const btn = view.artifactsEl.children.find((e) => e.className === 'turn-artifact-row')?.children[0];\n"
        "await btn.onclick();\n"
        "const cardTarget = btn.getAttribute('data-artifact-target');\n"
        "const cardTitle = btn.title;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  emitted, touchedCalls, previewArgs, fetchCalls, cardTarget, cardTitle,\n"
        "  browseTargetAfter: api.browseTarget,\n"
        "  previewTarget: drawer.preview.state?.target || '',\n"
        "  previewText: drawer.preview.state?.text || '',\n"
        "}));"
    )
    wt = "/Users/user/.nika/worktrees/demo-abc"
    assert out["emitted"] == [
        ["task-wt", [{"path": "docs/report.html", "target": wt}]]
    ]
    assert [c["target"] for c in out["touchedCalls"]] == ["", wt]
    assert out["previewArgs"] == ["docs/report.html", {"target": wt}]
    assert out["cardTarget"] == wt
    assert "本卡副本" in out["cardTitle"]
    assert out["fetchCalls"] == [{"path": "docs/report.html", "target": wt}]
    assert out["browseTargetAfter"] == ""
    assert out["previewTarget"] == wt
    assert "Worktree Report" in out["previewText"]


def test_worktree_context_note_in_annotation_and_preview_drafts() -> None:
    """Item 3: drafts from a non-main worktree carry a short worktree context note."""
    out = _run_node(
        f"import {{ formatAnnotationsDraft }} from '{_STATIC}diff_annotations.js';\n"
        f"import {{ formatElementPickDraft, formatPreviewErrorsDraft }} from '{_STATIC}preview_feedback.js';\n"
        f"import {{ ArtifactPreviewController }} from '{_STATIC}artifact_preview.js';\n"
        "const wt = '/tmp/worktrees/nika-card';\n"
        "const items = [{ path: 'src/a.py', line: 12, side: 'new', code: 'x = 1', comment: '改为常量' }];\n"
        "const mainAnn = formatAnnotationsDraft(items);\n"
        "const wtAnn = formatAnnotationsDraft(items, { worktreePath: wt });\n"
        "const mainPick = formatElementPickDraft({ tag: 'h1', selector: 'h1#t', id: 't', text: '标题' }, { path: 'index.html' });\n"
        "const wtPick = formatElementPickDraft({ tag: 'h1', selector: 'h1#t', id: 't', text: '标题' }, { path: 'index.html', worktreePath: wt });\n"
        "const mainErr = formatPreviewErrorsDraft([{ message: 'boom', line: 3 }], { path: 'index.html' });\n"
        "const wtErr = formatPreviewErrorsDraft([{ message: 'boom', line: 3 }], { path: 'index.html', worktreePath: wt });\n"
        "// End-to-end preview pick while opened from a worktree target appends without overwriting.\n"
        "const drafts = [];\n"
        "const host = fakeDoc.createElement('div');\n"
        "const api = { threadKey: 'web:t1', browseTarget: wt, fetchRaw: async () => ({ ok: true, status: 200, etag: '1', text: '<button id=\"go\">Go</button>' }) };\n"
        "const pv = new ArtifactPreviewController(fakeDoc, host, { api, drawer: { activeTab: 'preview' }, onSendToAgent: (t) => drafts.push(t) });\n"
        "await pv.openPath('index.html');\n"
        "pv.togglePicker();\n"
        "let frame = null; const walk = (e) => { if (e.tagName === 'IFRAME') frame = e; (e.children || []).forEach(walk); }; walk(host);\n"
        "frame.contentWindow = {};\n"
        "pv._onBridgeMessage({ source: frame.contentWindow, data: { source: 'nika-preview', channel: pv._channel, type: 'pick', tag: 'button', selector: 'button#go', id: 'go', text: 'Go' } });\n"
        "process.stdout.write(JSON.stringify({ mainAnn, wtAnn, mainPick, wtPick, mainErr, wtErr, drafts }));"
    )
    wt = "/tmp/worktrees/nika-card"
    note = f"本卡副本 {wt}，主仓尚未合入这些改动"
    assert "本卡副本" not in out["mainAnn"]
    assert "本卡副本" not in out["mainPick"]
    assert "本卡副本" not in out["mainErr"]
    assert note in out["wtAnn"]
    assert note in out["wtPick"]
    assert note in out["wtErr"]
    assert note in out["drafts"][0]
    assert "button#go" in out["drafts"][0]


def test_workspace_switch_clears_stale_preview_and_meta_inflight() -> None:
    """Item 5: switching workspace A -> B drops A's preview and in-flight meta."""
    from tests.test_web_preview import _DRAWER_SHIM

    out = _run_node(
        _DRAWER_SHIM
        + f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        "let pendingMetaResolve = null;\n"
        "const env = setupDrawer({\n"
        "  fetchRaw: async (p) => ({ ok: true, status: 200, etag: '1', text: '<h1>Repo A ' + p + '</h1>' }),\n"
        "});\n"
        "const api = env.api;\n"
        "api.meta = async () => ({ available: true, workspace: 'repoA' });\n"
        "const drawer = new WorkspaceDrawerController(fakeDoc, env.win, { api });\n"
        "await drawer.openPreviewPath('index.html');\n"
        "for (let i = 0; i < 6 && drawer._metaInflight; i++) await drawer._metaInflight;\n"
        "const beforePath = drawer.preview.state?.path || '';\n"
        "const beforeText = drawer.preview.state?.text || '';\n"
        # Hang an in-flight meta request, then switch workspace A -> B.
        "let hangMeta = true;\n"
        "api.meta = () => hangMeta\n"
        "  ? new Promise((r) => { pendingMetaResolve = r; hangMeta = false; })\n"
        "  : Promise.resolve({ available: true, workspace: 'repoB' });\n"
        "const staleMeta = drawer._refreshMeta({ force: true });\n"
        "const oldMetaReq = drawer._metaInflight;\n"
        "const hadInflight = Boolean(oldMetaReq);\n"
        "const appliedAfterSwitch = [];\n"
        "const origApply = drawer.applyWorkspaceMeta.bind(drawer);\n"
        "drawer.applyWorkspaceMeta = (m, opt) => { appliedAfterSwitch.push(m?.workspace || ''); return origApply(m, opt); };\n"
        "drawer.onWorkspaceChanged();\n"
        "const afterSwitch = {\n"
        "  previewState: drawer.preview.state,\n"
        "  previewKind: drawer.preview.kind,\n"
        "  metaReplaced: drawer._metaInflight !== oldMetaReq,\n"
        "  loadedKey: drawer._loadedKey,\n"
        "  wsAvailable: drawer._wsAvailable,\n"
        "};\n"
        "pendingMetaResolve({ available: true, workspace: 'repoA' });\n"
        "await staleMeta;\n"
        "const wsAfterStaleResolve = drawer._wsWorkspace;\n"
        "await drawer._metaInflight;\n"
        "const wsAfterNewResolve = drawer._wsWorkspace;\n"
        # Also check meta-driven root change clears preview.
        "await drawer.openPreviewPath('second.html');\n"
        "drawer.applyWorkspaceMeta({ available: true, workspace: 'repoC' });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  beforePath, beforeText, hadInflight, afterSwitch, appliedAfterSwitch, wsAfterNewResolve,\n"
        "  afterMetaRootChange: drawer.preview.state,\n"
        "  activeTab: drawer.activeTab,\n"
        "}));"
    )
    assert out["beforePath"] == "index.html"
    assert "Repo A" in out["beforeText"]
    assert out["hadInflight"] is True
    assert out["afterSwitch"]["previewState"] is None
    assert out["afterSwitch"]["previewKind"] == "empty"
    assert out["afterSwitch"]["metaReplaced"] is True
    assert "repoA" not in out["appliedAfterSwitch"]
    assert "repoB" in out["appliedAfterSwitch"]
    assert out["wsAfterNewResolve"] == "repoB"
    assert out["afterMetaRootChange"] is None
    assert out["activeTab"] == "preview"


def test_file_kind_tables_and_composer_insert_text_are_consistent() -> None:
    """Item 6: shared file-kind table across preview/links/drawer + composer.insertTextAtCursor."""
    out = _run_node(
        f"import {{ kindForPath, isPreviewablePath, isDocArtifactPath }} from '{_STATIC}file_kinds.js';\n"
        f"import {{ isPreviewablePath as previewExport }} from '{_STATIC}artifact_preview.js';\n"
        f"import {{ parseWorkspaceHref }} from '{_STATIC}path_links.js';\n"
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const exts = ['a.html', 'b.md', 'c.svg', 'd.mmd', 'e.mermaid', 'f.png', 'g.csv', 'h.pdf', 'i.py'];\n"
        "const table = exts.map((p) => ({\n"
        "  path: p,\n"
        "  kind: kindForPath(p),\n"
        "  previewable: isPreviewablePath(p),\n"
        "  previewExport: previewExport(p),\n"
        "  artifact: isDocArtifactPath(p),\n"
        "  linkPreview: parseWorkspaceHref('docs/' + p)?.preview ?? null,\n"
        "}));\n"
        "const input = fakeDoc.createElement('textarea');\n"
        "input.value = '已有草稿';\n"
        "input.selectionStart = input.selectionEnd = input.value.length;\n"
        "let focused = false;\n"
        "input.focus = () => { focused = true; };\n"
        "const c = new ComposerController(fakeDoc, { input });\n"
        "c.input = input;\n"
        "c.updateChrome = () => {};\n"
        "c.insertTextAtCursor('补充：`docs/d.mmd`');\n"
        "process.stdout.write(JSON.stringify({ table, draft: input.value, focused }));"
    )
    by_path = {r["path"]: r for r in out["table"]}
    for p, kind in (
        ("a.html", "html"),
        ("b.md", "markdown"),
        ("c.svg", "svg"),
        ("d.mmd", "mermaid"),
        ("e.mermaid", "mermaid"),
        ("f.png", "image"),
    ):
        row = by_path[p]
        assert row["kind"] == kind
        assert row["previewable"] is True
        assert row["previewExport"] is True
        assert row["artifact"] is True
        assert row["linkPreview"] is True
    for p in ("g.csv", "h.pdf", "i.py"):
        row = by_path[p]
        assert row["previewable"] is False
        assert row["previewExport"] is False
        assert row["artifact"] is False
        assert row["linkPreview"] is False
    assert out["draft"].startswith("已有草稿 ")
    assert "docs/d.mmd" in out["draft"]
    assert out["focused"] is True


@pytest.mark.asyncio
async def test_readonly_bash_routes_to_worktree_and_explicit_ws(
    tmp_path: Path,
) -> None:
    """Item 2: read-only bash shares normal bash cwd (worktree > /ws) and operand roots."""
    from types import SimpleNamespace

    from nextloop import Completed, ToolContext

    from nika.contracts import SessionIdentity, TaskKind
    from nika.core.tools import NikaToolRuntime
    from nika.storage.db import NikaLedger
    from nika.storage.ledger_records import ChildTaskSpec
    from nika.workspace.plan_mode import check_readonly_bash
    from nika.workspace.workspace import WorkspaceMount, _WorkspaceToolSet

    main_repo = tmp_path / "main_repo"
    sub_ws = main_repo / "sub_ws"
    worktree = tmp_path / ".nika" / "worktrees" / "repo-card"
    sub_ws.mkdir(parents=True)
    worktree.mkdir(parents=True)
    (main_repo / "main_only.txt").write_text("main\n", encoding="utf-8")
    (sub_ws / "sub_only.txt").write_text("from-sub-ws\n", encoding="utf-8")
    (worktree / "wt_only.txt").write_text("from-worktree\n", encoding="utf-8")

    ledger = NikaLedger(tmp_path / "ro.db")
    try:
        task = await ledger.create_card_agent_task(
            ChildTaskSpec(
                parent_task_id=None,
                origin_event_id="ev-ro",
                origin_call_id=None,
                thread_key="web:ro",
                kind=TaskKind.INGRESS,
                specialist="main",
                depth=0,
                prompt="inspect",
            )
        )
        await ledger.set_thread_workspace("web:ro", "sub_ws")

        mount = WorkspaceMount(
            roots=(main_repo,), scratch_roots=(tmp_path / "scratch",)
        )
        runtime = NikaToolRuntime()
        runtime.workspace_mount = mount
        runtime.watch_ledger = ledger
        runtime.bind_session(
            SessionIdentity(
                session_id="sess-ws",
                task_id=task.task_id,
                specialist="coder",
                kind=TaskKind.DISPATCH,
                depth=0,
            )
        )
        runtime.bind_session(
            SessionIdentity(
                session_id="sess-wt",
                task_id=task.task_id,
                specialist="coder",
                kind=TaskKind.DISPATCH,
                depth=0,
            )
        )
        wt_obj = SimpleNamespace(path=worktree, main_repo=main_repo)
        runtime.session_worktree = lambda sid: (
            wt_obj if sid == "sess-wt" else None
        )
        toolset = _WorkspaceToolSet(
            runtime,
            mount,
            {"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        )
        ctx_ws = ToolContext(
            session_id="sess-ws",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )
        ctx_wt = ToolContext(
            session_id="sess-wt",
            turn=1,
            step=1,
            cancel=asyncio.Event(),
        )

        # 1) Worktree session: read-only pwd + relative read hit the worktree.
        ok_wt, _ = await check_readonly_bash(
            runtime, {"command": "cat wt_only.txt"}, "sess-wt"
        )
        assert ok_wt is True
        pwd_wt = await toolset._readonly_bash({"command": "pwd"}, ctx_wt, "")
        assert isinstance(pwd_wt, Completed) and not pwd_wt.is_error, pwd_wt
        assert str(worktree.resolve()) in pwd_wt.content
        res_wt = await toolset._readonly_bash(
            {"command": "cat wt_only.txt"}, ctx_wt, ""
        )
        assert isinstance(res_wt, Completed) and not res_wt.is_error, res_wt
        assert "from-worktree" in res_wt.content

        # 2) Explicit /ws session (no worktree): pwd + relative read hit sub_ws.
        ok_ws, _ = await check_readonly_bash(
            runtime, {"command": "cat sub_only.txt"}, "sess-ws"
        )
        assert ok_ws is True
        pwd_ws = await toolset._readonly_bash({"command": "pwd"}, ctx_ws, "")
        assert isinstance(pwd_ws, Completed) and not pwd_ws.is_error, pwd_ws
        assert str(sub_ws.resolve()) in pwd_ws.content
        res_ws = await toolset._readonly_bash(
            {"command": "cat sub_only.txt"}, ctx_ws, ""
        )
        assert isinstance(res_ws, Completed) and not res_ws.is_error, res_ws
        assert "from-sub-ws" in res_ws.content

        # 3) Escape outside allowed roots stays denied.
        ok_escape, _ = await check_readonly_bash(
            runtime, {"command": "cat /etc/hosts"}, "sess-wt"
        )
        assert ok_escape is False
        ok_write, _ = await check_readonly_bash(
            runtime, {"command": "echo hi > wt_only.txt"}, "sess-wt"
        )
        assert ok_write is False
    finally:
        await ledger.close()


@pytest.mark.skipif(
    not Path(_CHROME).exists(), reason="headless Chrome unavailable"
)
@pytest.mark.asyncio
async def test_markdown_popout_renders_offline_katex_mermaid_and_local_svg(
    tmp_path: Path,
) -> None:
    """Item 4: popout HTML for Markdown includes KaTeX+fonts, Mermaid SVG, local SVG."""
    chrome = _CHROME

    import httpx
    import uvicorn
    import websockets

    from nika.storage.db import NikaLedger
    from nika.web.auth import SingleUserAuth
    from nika.web.http_app import HttpDaemonDeps, create_http_app
    from tests.test_dashboard import _CdpClient

    docs = tmp_path / "site" / "docs"
    docs.mkdir(parents=True)
    (docs / "fig.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="40">'
        '<rect width="120" height="40" fill="#cde"/>'
        '<text x="10" y="24">LOCAL_SVG</text></svg>',
        encoding="utf-8",
    )
    (docs / "lesson.md").write_text(
        "\n".join(
            [
                "# 课件弹窗",
                "",
                "公式 $E=mc^2$：",
                "",
                "$$\\int_0^1 x^2\\,dx$$",
                "",
                "```mermaid",
                'graph LR; A["节点 甲"] -->|"连线 乙"| B["结果 丙"]',
                "```",
                "",
                "![本地插图](./fig.svg)",
            ]
        ),
        encoding="utf-8",
    )
    ledger = NikaLedger(tmp_path / "pop.db")
    await ledger.set_thread_workspace("web:pop", "site")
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
    profile = tmp_path / "chrome-popout"
    proc = await asyncio.to_thread(
        subprocess.Popen,
        [
            chrome,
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
    try:
        ver_file = profile / "DevToolsActivePort"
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
                "Page.navigate", {"url": f"http://127.0.0.1:{port}/#web%3Apop"}
            )
            await cdp.wait_for("document.readyState === 'complete'")
            await cdp.eval(
                "(async () => { await fetch('/auth/login', { method: 'POST',"
                " headers: {'Content-Type':'application/json'},"
                " body: JSON.stringify({password:'pw'}) }); return true; })()"
            )
            await cdp.cmd("Page.reload")
            await cdp.wait_for("document.readyState === 'complete'")
            captured = await cdp.eval(
                r"""(async () => {
                  const { ArtifactPreviewController } = await import('/static/artifact_preview.js');
                  const { WorkspaceApiClient } = await import('/static/workspace_api.js');
                  let poppedHtml = '';
                  const origOpen = window.open;
                  window.open = (url) => { window.__popUrl = url; return { close() {} }; };
                  const api = new WorkspaceApiClient(window.fetch.bind(window));
                  api.setThread('web:pop');
                  const pv = new ArtifactPreviewController(document, document.createElement('div'), { api });
                  await pv.openPopoutPath('docs/lesson.md');
                  window.open = origOpen;
                  const shell = await (await fetch(window.__popUrl)).text();
                  const m = shell.match(/srcdoc="([\s\S]*)"/);
                  const doc = new DOMParser().parseFromString(shell, 'text/html');
                  const inner = doc.querySelector('iframe').getAttribute('srcdoc');
                  return { shellSandbox: doc.querySelector('iframe').getAttribute('sandbox'), inner };
                })()"""
            )
            assert captured["shellSandbox"] == ""
            inner = captured["inner"]
            assert '<span class="katex">' in inner, inner[:400]
            assert "data:font/woff2;base64," in inner
            assert "<svg" in inner and "节点" in inner and "连线" in inner
            assert "<foreignObject" not in inner
            assert "<script" not in inner.lower().replace("script-src", "")
            assert 'src="data:image/svg+xml;base64,' in inner

            # Render the inner popout srcdoc in a real sandboxed iframe.
            vis = await cdp.eval(
                "(async () => {"
                " const f = document.createElement('iframe');"
                " f.setAttribute('sandbox', '');"
                " f.style.cssText = 'width:800px;height:600px';"
                " document.body.appendChild(f);"
                " f.srcdoc = " + json.dumps(inner) + ";"
                " await new Promise((r) => { f.onload = r; });"
                " await new Promise((r) => setTimeout(r, 300));"
                " return true; })()"
            )
            assert vis is True
    finally:
        server.should_exit = True
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        await asyncio.to_thread(proc.wait, timeout=5)
        await asyncio.wait_for(serve_task, timeout=5)
        await ledger.close()
