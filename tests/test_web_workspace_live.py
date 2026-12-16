"""Live session-follow workspace panel frontend regression tests."""

from __future__ import annotations

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_code_viewer_highlight_uses_absolute_line_offset() -> None:
    out = _run_node(
        f"import {{ CodeViewerController }} from '{_STATIC}code_viewer.js';\n"
        "const api = {\n"
        "  file: async (path, opt) => ({\n"
        "    available: true,\n"
        "    path,\n"
        "    lang: 'python',\n"
        "    offset: opt.offset,\n"
        "    lines: ['def foo():', '    return 42'],\n"
        "    total_lines: 2000,\n"
        "    next_offset: null,\n"
        "    truncated: false,\n"
        "  }),\n"
        "};\n"
        "const root = fakeDoc.createElement('div');\n"
        "const cv = new CodeViewerController(fakeDoc, root, { api });\n"
        "await cv.openPath('big.py', { line: 1100 });\n"
        "await new Promise((r) => setTimeout(r, 30));\n"
        "const row = root.querySelectorAll('.cv-line').find(\n"
        "  (r) => r.getAttribute('data-line') === '1000',\n"
        ");\n"
        "const html = row?.querySelector('.cv-code')?.innerHTML || '';\n"
        "process.stdout.write(JSON.stringify({ html }));"
    )
    assert "hljs-" in out["html"], out


def test_activity_tracker_lru_sensitive_and_thread_isolation() -> None:
    out = _run_node(
        f"import {{ SessionActivityTracker, extractToolFileRefs, isSafeWorkspacePath }}\n"
        f"  from '{_STATIC}workspace_activity.js';\n"
        "const safe = [\n"
        "  isSafeWorkspacePath('src/nika/app.js'),\n"
        "  isSafeWorkspacePath('.env'),\n"
        "  isSafeWorkspacePath('/etc/passwd'),\n"
        "  isSafeWorkspacePath('../a.py'),\n"
        "  isSafeWorkspacePath('.ssh/id_rsa'),\n"
        "  isSafeWorkspacePath('https://evil.example/a.py'),\n"
        "];\n"
        "const refs = extractToolFileRefs({\n"
        "  name: 'edit', done: true,\n"
        "  ws: { op: 'write', path: 'src/nika/storage/db.py' },\n"
        "});\n"
        "const t = new SessionActivityTracker({ maxThreads: 2, maxFiles: 5 });\n"
        "t.setThread('web:t1');\n"
        "t.recordStep({ tools: [\n"
        "  { name: 'read', done: true, ws: { op: 'read', path: 'src/a.py' } },\n"
        "  { name: 'edit', done: true, ws: { op: 'write', path: 'src/sub/b.py' } },\n"
        "  { name: 'write', done: true, ws: { op: 'write', path: '.env' } },\n"
        "] }, { specialist: 'coder' });\n"
        "const t1Recent = t.recentFiles(8).map((r) => [r.path, r.op, r.specialists]);\n"
        "const t1Dir = t.activeDirectory();\n"
        "t.setThread('web:t2');\n"
        "const t2Empty = t.recentFiles(8).length;\n"
        "t.setThread('web:t3');\n"
        "t.setThread('web:t1');\n"
        "const evicted = t.recentFiles(8).length;\n"
        "t.setThread('web:t2');\n"
        "for (let i = 0; i < 7; i++) {\n"
        "  t.recordStep({ tools: [{ name: 'read', done: true, ws: { op: 'read', path: 'f' + i + '.py' } }] });\n"
        "}\n"
        "const capped = t.recentFiles(20).length;\n"
        "t.mergeTouched({ files: [{ path: 'f6.py', exists: false, specialists: ['eval'], op: 'write', last_seq: 9 }], latest_seq: 9 });\n"
        "const del = t.recentFiles(20).find((r) => r.path === 'f6.py');\n"
        "process.stdout.write(JSON.stringify({ safe, refs, t1Recent, t1Dir, t2Empty, evicted, capped, delExists: del?.exists }));"
    )
    assert out["safe"] == [True, False, False, False, False, False]
    assert out["refs"] == [
        {"path": "src/nika/storage/db.py", "op": "write", "line": 1, "endLine": 0, "tool": "edit"}
    ]
    assert out["t1Recent"] == [
        ["src/sub/b.py", "write", ["coder"]],
        ["src/a.py", "read", ["coder"]],
    ]
    assert out["t1Dir"] == "src/sub"
    assert out["t2Empty"] == 0
    assert out["evicted"] == 0
    assert out["capped"] == 5
    assert out["delExists"] is False


def test_workspace_api_inflight_coalescing_and_thread_abort() -> None:
    out = _run_node(
        f"import {{ WorkspaceApiClient }} from '{_STATIC}workspace_api.js';\n"
        "let fetches = 0;\n"
        "const c = new WorkspaceApiClient(async (url) => {\n"
        "  fetches += 1;\n"
        "  await new Promise((r) => setTimeout(r, 10));\n"
        "  return { ok: true, json: async () => ({ available: true, url }) };\n"
        "});\n"
        "c.setThread('web:1');\n"
        "const [a, b] = await Promise.all([c.meta(), c.meta()]);\n"
        "const afterMeta = fetches;\n"
        "await c.meta();\n"
        "const afterCached = fetches;\n"
        "let seenCheck = '';\n"
        "const c2 = new WorkspaceApiClient(async (url) => {\n"
        "  seenCheck = url;\n"
        "  return { ok: true, json: async () => ({ files: [] }) };\n"
        "});\n"
        "c2.setThread('web:1');\n"
        "await c2.touched(5, ['src/a.py', 'src/b.py']);\n"
        "process.stdout.write(JSON.stringify({ afterMeta, afterCached, same: a.url === b.url, seenCheck }));"
    )
    assert out["afterMeta"] == 1
    assert out["afterCached"] == 1
    assert out["same"] is True
    assert "after_seq=5" in out["seenCheck"]
    assert "check_paths=src%2Fa.py%2Csrc%2Fb.py" in out["seenCheck"]


def test_changes_panel_preserves_details_scroll_focus_and_deleted() -> None:
    out = _run_node(
        f"import {{ ChangesPanelController }} from '{_STATIC}changes_panel.js';\n"
        "let version = 1;\n"
        "const api = {\n"
        "  gitStatus: async () => ({ available: true, is_repo: true, branch: 'main', files: [{ path: 'src/a.py', status: 'M', staged: false, unstaged: true }] }),\n"
        "  touched: async () => ({ files: [{ path: 'src/gone.py', exists: version === 1, specialists: ['coder'], last_seq: version }], latest_seq: version }),\n"
        "  gitLog: async () => ({ commits: [] }),\n"
        "  invalidate() {},\n"
        "};\n"
        "const root = fakeDoc.createElement('div');\n"
        "const summaries = [];\n"
        "const panel = new ChangesPanelController(fakeDoc, root, { api, onSummary: (s) => summaries.push(s.changeCount) });\n"
        "await panel.refresh();\n"
        "const secs = root.querySelectorAll('.chg-sec');\n"
        "secs[0].open = false;\n"
        "secs[2].open = true;\n"
        "root.scrollTop = 77;\n"
        "const btn = root.querySelectorAll('button').find((b) => b.getAttribute('data-chg-diff') === 'src/a.py');\n"
        "btn.focus();\n"
        "version = 2;\n"
        "await panel.refresh({ force: true });\n"
        "const secs2 = root.querySelectorAll('.chg-sec');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  touchedOpen: secs2[0].open, gitOpen: secs2[1].open, logOpen: secs2[2].open,\n"
        "  scrollTop: root.scrollTop,\n"
        "  focusedDiff: fakeDoc.activeElement?.getAttribute?.('data-chg-diff'),\n"
        "  deletedText: root.textContent.includes('已删除'),\n"
        "  summaries,\n"
        "}));"
    )
    assert out["touchedOpen"] is False
    assert out["gitOpen"] is True
    assert out["logOpen"] is True
    assert out["scrollTop"] == 77
    assert out["focusedDiff"] == "src/a.py"
    assert out["deletedText"] is True
    assert out["summaries"] == [1, 1]


def test_code_viewer_external_change_respects_reading_and_unbound_cta() -> None:
    out = _run_node(
        f"import {{ CodeViewerController }} from '{_STATIC}code_viewer.js';\n"
        "let content = ['line1', 'line2'];\n"
        "const api = {\n"
        "  file: async (path, opt) => opt && opt.__unbound\n"
        "    ? { available: false, reason: 'workspace_not_set' }\n"
        "    : { available: true, path, offset: 1, lines: content, total_lines: content.length, truncated: false },\n"
        "};\n"
        "const root = fakeDoc.createElement('div');\n"
        "let bindClicks = 0;\n"
        "const cv = new CodeViewerController(fakeDoc, root, { api, onBindWorkspace: () => { bindClicks += 1; } });\n"
        "cv._renderUnbound();\n"
        "const byAttr = (el, attr) => el.querySelectorAll('button').find((b) => b.getAttribute(attr) !== null);\n"
        "root.listeners.click({ target: byAttr(root, 'data-cv-bind-ws') });\n"
        "await cv.openPath('a.py');\n"
        "cv._lastInteractAt = Date.now();\n"
        "content = ['line1-updated', 'line2'];\n"
        "const autoReloaded = cv.markExternalChange('a.py');\n"
        "await new Promise((r) => setTimeout(r, 5));\n"
        "const hasBanner = Boolean(root.querySelector('.cv-update-bar'));\n"
        "const stillOld = cv.state.lines[0] === 'line1';\n"
        "root.listeners.click({ target: byAttr(root, 'data-cv-reload') });\n"
        "await new Promise((r) => setTimeout(r, 5));\n"
        "const reloaded = cv.state.lines[0];\n"
        "cv._lastInteractAt = 0;\n"
        "content = ['line1-v3'];\n"
        "cv.markExternalChange('a.py');\n"
        "await new Promise((r) => setTimeout(r, 5));\n"
        "process.stdout.write(JSON.stringify({ bindClicks, autoReloaded, hasBanner, stillOld, reloaded, idleReloaded: cv.state.lines[0] }));"
    )
    assert out["bindClicks"] == 1
    assert out["autoReloaded"] is False
    assert out["hasBanner"] is True
    assert out["stillOld"] is True
    assert out["reloaded"] == "line1-updated"
    assert out["idleReloaded"] == "line1-v3"


def test_file_tree_invalidate_keeps_expanded_focus_scroll_and_recent() -> None:
    out = _run_node(
        f"import {{ FileTreeController }} from '{_STATIC}file_tree.js';\n"
        "let newFile = false;\n"
        "const api = {\n"
        "  meta: async () => ({ available: true, root_name: 'demo', followed: true, active_dir: 'src' }),\n"
        "  tree: async (dir) => ({\n"
        "    entries: dir === ''\n"
        "      ? [{ name: 'src', path: 'src', kind: 'dir' }]\n"
        "      : [\n"
        "          { name: 'a.py', path: 'src/a.py', kind: 'file' },\n"
        "          ...(newFile ? [{ name: 'b.py', path: 'src/b.py', kind: 'file' }] : []),\n"
        "        ],\n"
        "  }),\n"
        "};\n"
        "const root = fakeDoc.createElement('div');\n"
        "const previews = [];\n"
        "const ft = new FileTreeController(fakeDoc, root, { api, onPreviewFile: (p) => previews.push(p) });\n"
        "await ft.loadRoot();\n"
        "await ft.toggleDir('src');\n"
        "root.scrollTop = 42;\n"
        "const rowA = root.querySelectorAll('.ft-row').find((r) => r.getAttribute('data-tree-path') === 'src/a.py');\n"
        "rowA.focus();\n"
        "newFile = true;\n"
        "ft.setSessionState({\n"
        "  recent: Array.from({ length: 10 }, (_, i) => ({ path: 'src/f' + i + (i === 0 ? '.md' : '.py'), name: 'f' + i, op: i === 0 ? 'write' : 'read', specialists: ['coder'] })),\n"
        "  activeDir: 'src',\n"
        "});\n"
        "await ft.invalidatePaths(['src/b.py']);\n"
        "let scrolled = null;\n"
        "FakeEl.prototype.scrollIntoView = function(opt) { scrolled = [this.getAttribute('data-tree-path'), opt.block]; };\n"
        "ft.setActivePath('src/b.py', { scroll: true });\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const pvBtn = root.querySelectorAll('button').find((b) => b.getAttribute('data-ft-preview') !== null);\n"
        "root.listeners.click({ target: pvBtn });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  expanded: [...ft.expanded],\n"
        "  scrollTop: root.scrollTop,\n"
        "  focused: fakeDoc.activeElement?.getAttribute?.('data-tree-path'),\n"
        "  hasNew: ft.cache.get('src').some((e) => e.path === 'src/b.py'),\n"
        "  recentCount: root.querySelectorAll('.ft-recent-row').length,\n"
        "  scrolled, previews,\n"
        "  followedLabel: root.textContent.includes('自动跟随'),\n"
        "}));"
    )
    assert out["expanded"] == ["src"]
    assert out["scrollTop"] == 42
    assert out["focused"] == "src/a.py"
    assert out["hasNew"] is True
    assert out["recentCount"] == 8
    assert out["scrolled"] == ["src/b.py", "nearest"]
    assert out["previews"] == ["src/f0.md"]
    assert out["followedLabel"] is True


def test_drawer_1440_split_overlay_inert_and_step_tools() -> None:
    out = _run_node(
        f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        "const body = fakeDoc.createElement('div');\n"
        "body.className = 'studio-body';\n"
        "const topbar = fakeDoc.createElement('div');\n"
        "topbar.className = 'studio-topbar';\n"
        "const bottom = fakeDoc.createElement('div');\n"
        "bottom.className = 'studio-bottom';\n"
        "const sidebar = fakeDoc.createElement('aside');\n"
        "sidebar.id = 'sidebar';\n"
        "fakeDoc.querySelector = (sel) => ({\n"
        "  '.studio-body': body, '.studio-topbar': topbar, '.studio-bottom': bottom,\n"
        "}[sel] || null);\n"
        "const origGet = fakeDoc.getElementById;\n"
        "fakeDoc.getElementById = (id) => id === 'sidebar' ? sidebar : origGet(id);\n"
        "fakeDoc.getElementById('wsRollbackOverlay').classList.add('hidden');\n"
        "let gitCalls = 0;\n"
        "const api = {\n"
        "  threadKey: 'web:t1', setThread(tk) { this.threadKey = tk; }, invalidate() {},\n"
        "  meta: async () => ({ available: true, root_name: 'demo' }),\n"
        "  tree: async () => ({ entries: [] }),\n"
        "  file: async (p) => ({ available: true, path: p, offset: 1, lines: ['x'], total_lines: 1 }),\n"
        "  gitStatus: async () => { gitCalls += 1; return { available: true, is_repo: true, files: [{ path: 'src/a.py', status: 'M' }] }; },\n"
        "  touched: async () => ({ files: [] }),\n"
        "  gitLog: async () => ({ commits: [] }),\n"
        "};\n"
        "const win = { innerWidth: 1440, addEventListener() {} };\n"
        "const drawer = new WorkspaceDrawerController(fakeDoc, win, { api });\n"
        "await drawer.openFile('src/a.py');\n"
        "const splitOpen = drawer.isSplitOpen();\n"
        "const feedInertSplit = fakeDoc.getElementById('feed').inert;\n"
        "drawer.toggleSplit(false);\n"
        "const feedInertOverlay = fakeDoc.getElementById('feed').inert;\n"
        "const topbarInertOverlay = topbar.inert;\n"
        "drawer.closeOverlay({ restoreFocus: false });\n"
        "const closedOpen = drawer.isOpen();\n"
        "const feedAfterClose = fakeDoc.getElementById('feed').inert;\n"
        "// read-only step does not trigger git refresh\n"
        "drawer.onStepTools({ tools: [{ name: 'read', done: true, ws: { op: 'read', path: 'src/r.py' } }] }, { specialist: 'coder' });\n"
        "await new Promise((r) => setTimeout(r, 500));\n"
        "const gitAfterRead = gitCalls;\n"
        "drawer.openTab('changes');\n"
        "await new Promise((r) => setTimeout(r, 10));\n"
        "const beforeWrite = gitCalls;\n"
        "drawer.onStepTools({ tools: [{ name: 'edit', done: true, ws: { op: 'write', path: 'src/a.py' } }] }, { specialist: 'coder' });\n"
        "await new Promise((r) => setTimeout(r, 500));\n"
        "const gitAfterWrite = gitCalls;\n"
        "drawer.resetForLogout();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  splitOpen, feedInertSplit, feedInertOverlay, topbarInertOverlay,\n"
        "  closedOpen, feedAfterClose, gitAfterRead, gitDeltaWrite: gitAfterWrite - beforeWrite,\n"
        "  logoutTab: drawer.activeTab,\n"
        "}));"
    )
    assert out["splitOpen"] is True
    assert out["feedInertSplit"] is False
    assert out["feedInertOverlay"] is True
    assert out["topbarInertOverlay"] is True
    assert out["closedOpen"] is False
    assert out["feedAfterClose"] is False
    assert out["gitAfterRead"] == 0
    assert out["gitDeltaWrite"] >= 1
    assert out["logoutTab"] == "prompts"


def test_tool_card_sibling_open_btn_and_markdown_external_image_gate() -> None:
    out = _run_node(
        f"import {{ ToolCard }} from '{_STATIC}tool_cards.js';\n"
        f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        "const card = new ToolCard(fakeDoc);\n"
        "card.update({ name: 'edit', done: true, ws: { op: 'write', path: 'src/a.py' } });\n"
        "const nested = card.header.querySelectorAll('button').length;\n"
        "const openPath = card.openBtn.getAttribute('data-ws-path');\n"
        "card.setWorkspaceActive(true);\n"
        "const active = card.root.classList.contains('is-ws-active');\n"
        "const api = {\n"
        "  threadKey: 'web:t1', setThread() {},\n"
        "  fetchRaw: async () => ({ ok: true, status: 200, etag: 'e1', text: '![t](https://tracker.example/pixel.png) ![x](javascript:alert(1))' }),\n"
        "  rawUrl: (p) => '/raw/' + p,\n"
        "};\n"
        "const win = { innerWidth: 1920, addEventListener() {} };\n"
        "const drawer = new WorkspaceDrawerController(fakeDoc, win, { api });\n"
        "const origQSA = FakeEl.prototype.querySelectorAll;\n"
        "FakeEl.prototype.querySelectorAll = function(sel) {\n"
        "  const found = origQSA.call(this, sel);\n"
        "  if (this._innerHTML && sel === 'img') {\n"
        "    for (const m of this._innerHTML.matchAll(/<img[^>]*\\bsrc=\"([^\"]*)\"[^>]*>/g)) {\n"
        "      const im = fakeDoc.createElement('img');\n"
        "      im.setAttribute('src', m[1]);\n"
        "      im.removeAttribute = (k) => { delete im.attrs[k]; delete im[k]; };\n"
        "      this.appendChild(im);\n"
        "      found.push(im);\n"
        "    }\n"
        "  }\n"
        "  return found;\n"
        "};\n"
        "await drawer.openPreviewPath('doc.md');\n"
        "const root = fakeDoc.getElementById('wsArtifactPreview');\n"
        "const extBtn = root.querySelectorAll('button').find((b) => b.getAttribute('data-ap-ext-load') !== null);\n"
        "const blockedSrc = extBtn?.getAttribute('data-ap-ext-load') || '';\n"
        "process.stdout.write(JSON.stringify({ nested, openPath, active, hasExtBtn: Boolean(extBtn), blockedSrc }));"
    )
    assert out["nested"] == 0
    assert out["openPath"] == "src/a.py"
    assert out["active"] is True
    assert out["hasExtBtn"] is True
    assert out["blockedSrc"] == "https://tracker.example/pixel.png"


def test_styles_css_braces_balanced_and_split_rules_not_swallowed() -> None:
    from tests.support import REPO_ROOT

    css = (REPO_ROOT / "src/nika/web/static/styles.css").read_text(encoding="utf-8")
    assert css.count("{") == css.count("}"), (
        css.count("{"),
        css.count("}"),
    )
    q_idx = css.index(".queue-edit-input {")
    close_idx = css.index("\n}", q_idx)
    find_idx = css.index(".find-bar {")
    assert close_idx < find_idx, ".queue-edit-input swallows .find-bar"
    split_idx = css.index(".studio-body.ws-drawer-open.ws-drawer-split .ws-drawer")
    depth = 0
    for ch in css[:split_idx]:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
    assert depth <= 1, f"split rule nested at depth {depth}"


def test_code_viewer_reload_keeps_offset_window_at_line_800() -> None:
    out = _run_node(
        f"import {{ CodeViewerController }} from '{_STATIC}code_viewer.js';\n"
        "const offsets = [];\n"
        "const api = {\n"
        "  file: async (path, opt) => {\n"
        "    const offset = Number(opt.offset) || 1;\n"
        "    offsets.push(offset);\n"
        "    return {\n"
        "      available: true, path, lang: 'python', offset,\n"
        "      lines: Array.from({ length: 500 }, (_, i) => 'line ' + (offset + i)),\n"
        "      total_lines: 1200, next_offset: offset + 500, truncated: false,\n"
        "    };\n"
        "  },\n"
        "};\n"
        "const cv = new CodeViewerController(fakeDoc, fakeDoc.createElement('div'), { api });\n"
        "await cv.openPath('big.py', { line: 800 });\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const before = { firstLine: cv.state.firstLine, selStart: cv.state.selStart };\n"
        "cv.markExternalChange('big.py');\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const after = {\n"
        "  firstLine: cv.state.firstLine,\n"
        "  lastLoaded: cv.state.firstLine + cv.state.lines.length - 1,\n"
        "  selStart: cv.state.selStart,\n"
        "};\n"
        "process.stdout.write(JSON.stringify({ before, after, offsets }));"
    )
    assert out["before"]["firstLine"] == 700
    assert out["after"]["firstLine"] >= 700
    assert out["after"]["firstLine"] <= 800 <= out["after"]["lastLoaded"]
    assert out["offsets"][-1] >= 700


def test_workspace_step_ui_sync_coalesced_and_dirty_checked() -> None:
    out = _run_node(
        f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        "const rafs = mockAnimationFrames();\n"
        "const win = { innerWidth: 1440, addEventListener() {}, removeEventListener() {}, setTimeout, clearTimeout };\n"
        "const api = { threadKey: 'web:perf', setThread() {}, invalidate() {} };\n"
        "const drawer = new WorkspaceDrawerController(fakeDoc, win, { api });\n"
        "let treeRenders = 0;\n"
        "drawer.fileTree.meta = { available: true, active_dir: 'src' };\n"
        "drawer.fileTree._renderHead = () => { treeRenders += 1; };\n"
        "drawer.fileTree._renderRecent = () => { treeRenders += 1; };\n"
        "drawer.fileTree._renderTree = () => { treeRenders += 1; };\n"
        "drawer.fileTree._sessionSig = null;\n"
        "let cardScans = 0;\n"
        "drawer.feedEl = {\n"
        "  querySelectorAll(sel) {\n"
        "    if (sel === '.tool-card') cardScans += 1;\n"
        "    return [];\n"
        "  },\n"
        "};\n"
        "for (let i = 0; i < 5; i++) drawer._notifyActiveFile('src/a.py');\n"
        "drawer._notifyActiveFile('src/b.py');\n"
        "const stepPayload = (p) => ({\n"
        "  step: 1,\n"
        "  tools: [{ index: 0, name: 'read', done: true, ws: { op: 'read', path: p } }],\n"
        "});\n"
        "for (let i = 0; i < 10; i++) drawer.onStepTools(stepPayload('src/same.py'));\n"
        "const beforeFrame = treeRenders;\n"
        "for (const [, fn] of [...rafs]) fn();\n"
        "rafs.clear();\n"
        "const afterFirstFrame = treeRenders;\n"
        "for (let i = 0; i < 5; i++) drawer.onStepTools(stepPayload('src/same.py'));\n"
        "for (const [, fn] of [...rafs]) fn();\n"
        "rafs.clear();\n"
        "const afterSamePathFrame = treeRenders;\n"
        "// Terminal settle flushes synchronously when a new path arrives.\n"
        "drawer.onStepTools(stepPayload('src/final.py'));\n"
        "drawer.onTurnSettled();\n"
        "const afterSettledSync = treeRenders;\n"
        "if (drawer._activityTimer) clearTimeout(drawer._activityTimer);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  cardScans, beforeFrame, afterFirstFrame, afterSamePathFrame, afterSettledSync,\n"
        "}));"
    )
    assert out["cardScans"] == 2
    assert out["beforeFrame"] == 0
    assert out["afterFirstFrame"] == 3
    assert out["afterSamePathFrame"] == 3
    assert out["afterSettledSync"] == 6
