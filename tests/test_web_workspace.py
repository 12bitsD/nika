"""Node module tests for workspace drawer, code viewer, path links, palette."""

from __future__ import annotations

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node

_TREE_SHIM = r"""
const SHOW_TEXT = 4;
globalThis.NodeFilter = { SHOW_TEXT };
fakeDoc.createTextNode = (text) => {
  const el = new FakeEl('#text');
  return Object.assign(el, { nodeType: 3, textContent: text, data: text });
};
fakeDoc.createTreeWalker = (root, whatToShow) => {
  const nodes = [];
  const visit = (el) => {
    for (const c of el.children || []) {
      if (c.nodeType === 3) nodes.push(c);
      else visit(c);
    }
  };
  visit(root);
  let i = -1;
  return { nextNode: () => (++i < nodes.length ? nodes[i] : null) };
};
function makeCode(doc, text, parents = []) {
  const code = doc.createElement('code');
  const tn = doc.createTextNode(text);
  code.appendChild(tn);
  let cur = code;
  for (const tag of [...parents].reverse()) {
    const p = doc.createElement(tag);
    p.appendChild(cur);
    cur = p;
  }
  return { root: cur, code };
}
function countTag(el, tag) {
  let n = el.tagName === tag.toUpperCase() ? 1 : 0;
  for (const c of el.children || []) n += countTag(c, tag);
  return n;
}
function collectByAttr(el, attr, out = []) {
  if (el.getAttribute && el.getAttribute(attr) !== null) out.push(el);
  for (const c of el.children || []) collectByAttr(c, attr, out);
  return out;
}
"""


def test_parse_inline_code_path_strict_rules() -> None:
    out = _run_node(
        f"import {{ parseInlineCodePath }} from '{_STATIC}path_links.js';\n"
        "const accepted = [\n"
        "  'src/nika/storage/db.py:42',\n"
        "  'apps/foo/bar.go#L10-L20',\n"
        "  './a/b.ts:5',\n"
        "  './README.md',\n"
        "  'pkg/foo.go:42:50',\n"
        "].map(parseInlineCodePath);\n"
        "const rejected = [\n"
        "  'https://example.com/a/b',\n"
        "  'http://foo.io/src/a.py',\n"
        "  'Node.js',\n"
        "  'os.open',\n"
        "  'a/b',\n"
        "  '1/2.3',\n"
        "  '10/20',\n"
        "  '../../etc/passwd',\n"
        "  '.env',\n"
        "  'a\\\\b.py',\n"
        "  '/etc/passwd',\n"
        "  'README.md',\n"
        "  'see src/a.py now',\n"
        "].map(parseInlineCodePath);\n"
        "process.stdout.write(JSON.stringify({ accepted, rejected }));"
    )
    assert out["accepted"][0] == {
        "path": "src/nika/storage/db.py",
        "line": 42,
        "endLine": 0,
    }
    assert out["accepted"][1] == {
        "path": "apps/foo/bar.go",
        "line": 10,
        "endLine": 20,
    }
    assert out["accepted"][2] == {
        "path": "a/b.ts",
        "line": 5,
        "endLine": 0,
    }
    assert out["accepted"][3]["path"] == "README.md"
    assert out["accepted"][4] == {
        "path": "pkg/foo.go",
        "line": 42,
        "endLine": 50,
    }
    assert all(x is None for x in out["rejected"])


def test_linkify_inline_code_paths_idempotent_and_xss_safe() -> None:
    out = _run_node(
        _TREE_SHIM
        + "import {\n"
        + "  linkifyInlineCodePaths, bindWorkspacePathLinks,\n"
        + f"}} from '{_STATIC}path_links.js';\n"
        "const host = fakeDoc.createElement('div');\n"
        "const c1 = makeCode(fakeDoc, 'src/nika/storage/db.py:42');\n"
        "host.appendChild(c1.root);\n"
        "linkifyInlineCodePaths(host, fakeDoc);\n"
        "const firstCount = collectByAttr(host, 'data-ws-path').length;\n"
        "linkifyInlineCodePaths(host, fakeDoc);\n"
        "const secondCount = collectByAttr(host, 'data-ws-path').length;\n"
        "const nestedButtons = host.querySelectorAll('button').some(\n"
        "  (b) => collectByAttr(b, 'data-ws-path').length > 1 ||\n"
        "       b.querySelectorAll('button').length > 0,\n"
        ");\n"
        "const mixed = makeCode(\n"
        "  fakeDoc, 'See (src/a.py:12), then src/b.py.');\n"
        "linkifyInlineCodePaths(mixed.root, fakeDoc);\n"
        "const mixedLinks = collectByAttr(mixed.root, 'data-ws-path').map(\n"
        "  (b) => [b.getAttribute('data-ws-path'),\n"
        "          b.getAttribute('data-ws-line')],\n"
        ");\n"
        "const bad = makeCode(\n"
        "  fakeDoc,\n"
        "  'https://example.com/a/b http://foo.io/src/a.py ' +\n"
        "  'Node.js os.open a/b 1/2.3 ../../etc/passwd .env',\n"
        ");\n"
        "linkifyInlineCodePaths(bad.root, fakeDoc);\n"
        "const badCount = collectByAttr(bad.root, 'data-ws-path').length;\n"
        "const blocked = ['pre', 'a', 'button'].map((tag) => {\n"
        "  const item = makeCode(\n"
        "    fakeDoc, 'src/a.py', [tag]);\n"
        "  linkifyInlineCodePaths(item.root, fakeDoc);\n"
        "  return collectByAttr(item.root, 'data-ws-path').length;\n"
        "});\n"
        "const xss = makeCode(\n"
        "  fakeDoc, '<img src=x onerror=window.__xss=1> src/a.py');\n"
        "linkifyInlineCodePaths(xss.root, fakeDoc);\n"
        "const xssImgs = countTag(xss.root, 'img');\n"
        "const xssText = xss.root.textContent;\n"
        "const opened = [];\n"
        "bindWorkspacePathLinks(host, {\n"
        "  onOpenPath: (p, opt) => opened.push([p, opt]),\n"
        "});\n"
        "const btn = collectByAttr(host, 'data-ws-path')[0];\n"
        "let prevented = false;\n"
        "host.listeners.click({\n"
        "  target: btn, preventDefault: () => { prevented = true; },\n"
        "});\n"
        "process.stdout.write(JSON.stringify({\n"
        "  firstCount, secondCount, nestedButtons, text: c1.root.textContent,\n"
        "  mixedLinks, mixedText: mixed.root.textContent, badCount, blocked,\n"
        "  xssImgs, xssText, opened, prevented,\n"
        "  xssFlag: globalThis.window?.__xss ?? null,\n"
        "}));"
    )
    assert out["firstCount"] == 1
    assert out["secondCount"] == 1
    assert out["nestedButtons"] is False
    assert out["text"] == "src/nika/storage/db.py:42"
    assert out["mixedLinks"] == [["src/a.py", "12"], ["src/b.py", "1"]]
    assert out["mixedText"] == "See (src/a.py:12), then src/b.py."
    assert out["badCount"] == 0
    assert out["blocked"] == [0, 0, 0]
    assert out["xssImgs"] == 0
    assert "<img src=x onerror=window.__xss=1>" in out["xssText"]
    assert out["xssFlag"] is None
    assert out["opened"] == [["src/nika/storage/db.py", {"line": 42, "endLine": 0}]]
    assert out["prevented"] is True


def test_fuzzy_path_score_and_palette_items() -> None:
    out = _run_node(
        f"import {{\n"
        f"  fuzzyPathScore, buildFilePaletteItems,\n"
        f"}} from '{_STATIC}palette_items.js';\n"
        "const files = [\n"
        "  'src/nika/storage/db.py', 'README.md',\n"
        "  'docs/deep/nested/about_db_python.md',\n"
        "];\n"
        "const sBase = fuzzyPathScore('dbpy', 'src/nika/storage/db.py');\n"
        "const sDeep = fuzzyPathScore(\n"
        "  'dbpy', 'docs/deep/nested/about_db_python.md');\n"
        "const sMiss = fuzzyPathScore('zzz', 'src/nika/storage/db.py');\n"
        "const opened = [];\n"
        "const quoted = [];\n"
        "const items = buildFilePaletteItems(files, 'db', {\n"
        "  onOpen: (p) => opened.push(p), onQuote: (p) => quoted.push(p),\n"
        "});\n"
        "items[0].run();\n"
        "items[0].quote();\n"
        "const many = buildFilePaletteItems(\n"
        "  Array.from({ length: 80 }, (_, i) => 'src/f' + i + '.py'), '', {},\n"
        ");\n"
        "const out = { sBase, sDeep, sMiss, top: items[0], opened, quoted,\n"
        "  capped: many.length };\n"
        "process.stdout.write(JSON.stringify(out));"
    )
    assert out["sBase"] > out["sDeep"] > 0
    assert out["sMiss"] == -1
    assert out["top"]["label"] == "db.py"
    assert out["top"]["hint"] == "src/nika/storage"
    assert out["opened"] == ["src/nika/storage/db.py"]
    assert out["quoted"] == ["src/nika/storage/db.py"]
    assert out["capped"] == 50


def test_palette_files_mode_lazy_fetch_enter_and_tab() -> None:
    out = _run_node(
        f"import {{ CommandPalette }} from '{_STATIC}palette.js';\n"
        "const pEls = makePaletteEls();\n"
        "pEls.overlay.classList.add('hidden');\n"
        "let fetches = 0;\n"
        "const opened = [];\n"
        "const quoted = [];\n"
        "const cp = new CommandPalette(fakeDoc, pEls, {\n"
        "  commands: () => [],\n"
        "  starterItems: () => [], sessionItems: () => [],\n"
        "  fileItems: async () => {\n"
        "    fetches += 1;\n"
        "    return { files: ['src/nika/storage/db.py', 'src/nika/web/http_app.py'] };\n"
        "  },\n"
        "  openFile: (p) => opened.push(p),\n"
        "  quoteFile: (p) => quoted.push(p),\n"
        "  focusComposer: () => {},\n"
        "});\n"
        "const beforeOpen = fetches;\n"
        "cp.open('files');\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "cp.els.input.value = 'dbpy';\n"
        "cp.render();\n"
        "cp.handleKey({ key: 'Tab', preventDefault: () => {} });\n"
        "cp.open('files');\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "cp.handleKey({ key: 'Enter', preventDefault: () => {} });\n"
        "const out = { beforeOpen, fetches, opened, quoted };\n"
        "process.stdout.write(JSON.stringify(out));"
    )
    assert out["beforeOpen"] == 0
    assert out["fetches"] == 2
    assert out["quoted"] == ["src/nika/storage/db.py"]
    assert out["opened"] == ["src/nika/storage/db.py"]


def test_parse_unified_diff_and_pair_side_by_side() -> None:
    out = _run_node(
        f"import {{\n"
        f"  parseUnifiedDiff, pairSideBySide,\n"
        f"}} from '{_STATIC}changes_panel.js';\n"
        "const patch = [\n"
        "  'diff --git a/a.py b/a.py',\n"
        "  '--- a/a.py',\n"
        "  '+++ b/a.py',\n"
        "  '@@ -1,4 +1,4 @@ def f():',\n"
        "  ' keep = 1',\n"
        "  '-old = 2',\n"
        "  '-older = 3',\n"
        "  '+new = 20',\n"
        "  '+added = 30',\n"
        "  '+extra = 40',\n"
        "  ' tail = 4',\n"
        "].join('\\n');\n"
        "const hunks = parseUnifiedDiff(patch);\n"
        "const pairs = pairSideBySide(hunks);\n"
        "process.stdout.write(JSON.stringify({ hunks, pairs }));"
    )
    assert len(out["hunks"]) == 1
    assert out["hunks"][0]["oldStart"] == 1
    assert out["hunks"][0]["newStart"] == 1
    assert len(out["hunks"][0]["rows"]) == 7
    pairs = out["pairs"]
    assert pairs[0]["type"] == "hunk"
    assert pairs[1]["type"] == "ctx"
    assert pairs[2]["type"] == "mod"
    assert pairs[2]["left"]["ln"] == 2
    assert pairs[2]["right"]["ln"] == 2
    assert pairs[4]["type"] == "add"
    assert pairs[4]["left"] is None
    assert pairs[4]["right"]["text"] == "extra = 40"


def test_composer_insert_at_cursor_preserves_draft() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const c = makeComposer(ComposerController);\n"
        "c.setInputValue('看下这里');\n"
        "c.input.selectionStart = 4;\n"
        "c.input.selectionEnd = 4;\n"
        "c.insertTextAtCursor('`src/a.py#L10-L12`');\n"
        "process.stdout.write(JSON.stringify({ value: c.input.value }));"
    )
    assert out["value"] == "看下这里 `src/a.py#L10-L12`"


def test_drawer_esc_and_rollback_preserve_draft_without_network() -> None:
    out = _run_node(
        f"import {{ WorkspaceDrawerController }}\n"
        f"  from '{_STATIC}workspace_drawer.js';\n"
        + f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const body = fakeDoc.createElement('div');\n"
        "body.className = 'studio-body';\n"
        "fakeDoc.querySelector = (sel) =>\n"
        "  sel === '.studio-body' ? body : null;\n"
        "const feed = fakeDoc.getElementById('feed');\n"
        "const overlay = fakeDoc.getElementById('wsRollbackOverlay');\n"
        "overlay.classList.add('hidden');\n"
        "let apiCalls = 0;\n"
        "const api = {\n"
        "  threadKey: 'web:t1',\n"
        "  setThread() {}, invalidate() {},\n"
        "  gitStatus: async () => {\n"
        "    apiCalls += 1; return { available: false };\n"
        "  },\n"
        "  touched: async () => ({ files: [] }),\n"
        "  gitLog: async () => ({ commits: [] }),\n"
        "  meta: async () => ({ available: false }),\n"
        "};\n"
        "const composer = makeComposer(ComposerController);\n"
        "composer.setInputValue('draft 123');\n"
        "composer.focus();\n"
        "const win = { innerWidth: 390 };\n"
        "const drawer = new WorkspaceDrawerController(\n"
        "  fakeDoc, win, { api, composer });\n"
        "drawer.openTab('files');\n"
        "const feedInertOpen = feed.inert;\n"
        "const overlayOpen = drawer.isOverlayOpen();\n"
        "drawer.closeOverlay();\n"
        "const afterEsc = {\n"
        "  open: drawer.isOverlayOpen(),\n"
        "  inert: feed.inert,\n"
        "  value: composer.input.value,\n"
        "  focused: fakeDoc.activeElement === composer.input,\n"
        "};\n"
        "drawer.openRollbackConfirm('src/a.py');\n"
        "const modalShown = drawer.isRollbackOpen();\n"
        "const modalPath =\n"
        "  fakeDoc.getElementById('wsRollbackPath').textContent;\n"
        "drawer.confirmRollback();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  feedInertOpen, overlayOpen, afterEsc, modalShown, modalPath,\n"
        "  modalAfter: drawer.isRollbackOpen(),\n"
        "  finalValue: composer.input.value, apiCalls,\n"
        "}));"
    )
    assert out["feedInertOpen"] is True
    assert out["overlayOpen"] is True
    assert out["afterEsc"] == {
        "open": False,
        "inert": False,
        "value": "draft 123",
        "focused": True,
    }
    assert out["modalShown"] is True
    assert out["modalPath"] == "src/a.py"
    assert out["modalAfter"] is False
    assert "draft 123" in out["finalValue"]
    assert "回滚到 HEAD" in out["finalValue"]
    assert out["apiCalls"] == 0


def test_cmd_p_shortcut_respects_modal_and_visibility_gate() -> None:
    out = _run_node(
        f"import {{ bindGlobalUi }} from '{_STATIC}controls.js';\n"
        "const doc = Object.assign(new FakeEl(), {\n"
        "  getElementById: fakeDoc.getElementById,\n"
        "});\n"
        "const appEl = fakeDoc.getElementById('appView');\n"
        "let allow = true;\n"
        "let opened = 0;\n"
        "bindGlobalUi(doc, new FakeEl(), {\n"
        "  onLogin: () => {}, onDropFiles: () => {},\n"
        "  onTogglePalette: () => {}, onEscape: () => {},\n"
        "  onHashThread: () => {},\n"
        "  canOpenFiles: () => allow,\n"
        "  onOpenFiles: () => { opened += 1; },\n"
        "});\n"
        "const fire = (key, mod) => {\n"
        "  const ev = {\n"
        "    key, metaKey: mod === 'meta', ctrlKey: mod === 'ctrl',\n"
        "    altKey: false, shiftKey: false, defaultPrevented: false,\n"
        "    preventDefault() { this.defaultPrevented = true; },\n"
        "  };\n"
        "  doc.listeners.keydown(ev);\n"
        "  return ev.defaultPrevented;\n"
        "};\n"
        "const chatMeta = fire('p', 'meta');\n"
        "const chatCtrl = fire('p', 'ctrl');\n"
        "allow = false;\n"
        "const modalOpen = fire('p', 'meta');\n"
        "allow = true;\n"
        "appEl.classList.add('hidden');\n"
        "const loginVisible = fire('p', 'meta');\n"
        "const res = { chatMeta, chatCtrl, modalOpen, loginVisible, opened };\n"
        "process.stdout.write(JSON.stringify(res));"
    )
    assert out["chatMeta"] is True
    assert out["chatCtrl"] is True
    assert out["modalOpen"] is False
    assert out["loginVisible"] is False
    assert out["opened"] == 2


def test_mount_code_block_actions_is_idempotent() -> None:
    out = _run_node(
        f"import {{ mountCodeBlockActions }} from '{_STATIC}code_preview.js';\n"
        "const wrap = fakeDoc.createElement('div');\n"
        "const block = fakeDoc.createElement('div');\n"
        "block.className = 'code-block';\n"
        "const actions = fakeDoc.createElement('div');\n"
        "actions.className = 'code-actions';\n"
        "block.appendChild(actions);\n"
        "wrap.appendChild(block);\n"
        "mountCodeBlockActions(wrap, fakeDoc);\n"
        "mountCodeBlockActions(wrap, fakeDoc);\n"
        "process.stdout.write(JSON.stringify({\n"
        "  count: actions.children.length,\n"
        "  classes: actions.children.map((b) => b.className),\n"
        "}));"
    )
    assert out["count"] == 3
    assert out["classes"] == ["code-open", "code-download", "code-send"]


def test_code_viewer_lang_mapping_and_path_ref() -> None:
    out = _run_node(
        f"import {{ extToLang, formatPathRef }}\n"
        f"  from '{_STATIC}code_viewer.js';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  py: extToLang('src/nika/storage/db.py'),\n"
        "  ts: extToLang('web/app.tsx'),\n"
        "  unknown: extToLang('Makefile'),\n"
        "  single: formatPathRef('src/a.py', 7, 7),\n"
        "  range: formatPathRef('src/a.py', 25, 10),\n"
        "}));"
    )
    assert out["py"] == "python"
    assert out["ts"] == "typescript"
    assert out["unknown"] == "plaintext"
    assert out["single"] == "`src/a.py#L7`"
    assert out["range"] == "`src/a.py#L10-L25`"


def test_palette_close_notifies_visibility_to_clear_inert() -> None:
    out = _run_node(
        f"import {{ CommandPalette }} from '{_STATIC}palette.js';\n"
        "const pEls = makePaletteEls();\n"
        "pEls.overlay.classList.add('hidden');\n"
        "const events = [];\n"
        "const cp = new CommandPalette(fakeDoc, pEls, {\n"
        "  commands: () => [], starterItems: () => [],\n"
        "  sessionItems: () => [],\n"
        "  onVisibilityChange: () => events.push(cp.isOpen()),\n"
        "});\n"
        "cp.open('files');\n"
        "cp.close();\n"
        "process.stdout.write(JSON.stringify({ events }));"
    )
    assert out["events"] == [True, False]


def test_drawer_open_and_workspace_gate_controls_cmd_p() -> None:
    out = _run_node(
        f"import {{ WorkspaceDrawerController }}\n"
        f"  from '{_STATIC}workspace_drawer.js';\n"
        f"import {{ bindGlobalUi }} from '{_STATIC}controls.js';\n"
        "const body = fakeDoc.createElement('div');\n"
        "body.className = 'studio-body';\n"
        "const doc = Object.assign(new FakeEl(), {\n"
        "  getElementById: fakeDoc.getElementById,\n"
        "  createElement: fakeDoc.createElement,\n"
        "  querySelector: (sel) => (sel === '.studio-body' ? body : null),\n"
        "});\n"
        "const appEl = doc.getElementById('appView');\n"
        "doc.getElementById('wsRollbackOverlay').classList.add('hidden');\n"
        "let wsAvailable = true;\n"
        "const api = {\n"
        "  threadKey: 'web:t1', setThread() {}, invalidate() {},\n"
        "  meta: async () => ({ available: wsAvailable }),\n"
        "  tree: async () => ({ entries: [] }),\n"
        "};\n"
        "const drawer = new WorkspaceDrawerController(\n"
        "  doc, { innerWidth: 1280 }, { api });\n"
        "let opened = 0;\n"
        "bindGlobalUi(doc, new FakeEl(), {\n"
        "  onLogin: () => {}, onDropFiles: () => {},\n"
        "  onTogglePalette: () => {}, onEscape: () => {},\n"
        "  onHashThread: () => {},\n"
        "  canOpenFiles: () => !appEl.classList.contains('hidden') &&\n"
        "    drawer.isOpen() && drawer.hasWorkspace(),\n"
        "  onOpenFiles: () => { opened += 1; },\n"
        "});\n"
        "const press = () => {\n"
        "  const ev = {\n"
        "    key: 'p', ctrlKey: true, metaKey: false, altKey: false,\n"
        "    shiftKey: false, defaultPrevented: false,\n"
        "    preventDefault() { this.defaultPrevented = true; },\n"
        "  };\n"
        "  doc.listeners.keydown(ev);\n"
        "  return ev.defaultPrevented;\n"
        "};\n"
        "const closedIntercepted = press();\n"
        "drawer.openTab('prompts');\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const openWithWs = press();\n"
        "drawer.closeOverlay();\n"
        "const closedAgain = press();\n"
        "wsAvailable = false;\n"
        "drawer.setThread('web:no_ws');\n"
        "drawer.openTab('prompts');\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const openNoWs = press();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  closedIntercepted, openWithWs, closedAgain, openNoWs, opened,\n"
        "}));"
    )
    assert out == {
        "closedIntercepted": False,
        "openWithWs": True,
        "closedAgain": False,
        "openNoWs": False,
        "opened": 1,
    }


def test_switching_threads_clears_stale_file_tree() -> None:
    out = _run_node(
        f"import {{ WorkspaceDrawerController }}\n"
        f"  from '{_STATIC}workspace_drawer.js';\n"
        "const body = fakeDoc.createElement('div');\n"
        "body.className = 'studio-body';\n"
        "fakeDoc.querySelector = (sel) =>\n"
        "  sel === '.studio-body' ? body : null;\n"
        "const api = {\n"
        "  threadKey: 'web:t1',\n"
        "  setThread(tk) { this.threadKey = tk; },\n"
        "  invalidate() {},\n"
        "  meta: async () => ({ available: true, root_name: api.threadKey }),\n"
        "  tree: async () => ({\n"
        "    entries: [{\n"
        "      name: api.threadKey === 'web:t1'\n"
        "        ? 'alpha_only.py' : 'beta_only.py',\n"
        "      path: api.threadKey === 'web:t1'\n"
        "        ? 'alpha_only.py' : 'beta_only.py',\n"
        "      kind: 'file',\n"
        "    }],\n"
        "  }),\n"
        "};\n"
        "const drawer = new WorkspaceDrawerController(\n"
        "  fakeDoc, { innerWidth: 1920 }, { api });\n"
        "drawer.openTab('files');\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const t1Names = drawer.fileTree.cache.get('').map((e) => e.name);\n"
        "drawer.setThread('web:t2');\n"
        "const cacheAfterSwitch = drawer.fileTree.cache.size;\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const t2Names = drawer.fileTree.cache.get('').map((e) => e.name);\n"
        "const out = { t1Names, cacheAfterSwitch, t2Names };\n"
        "process.stdout.write(JSON.stringify(out));"
    )
    assert out["t1Names"] == ["alpha_only.py"]
    assert out["cacheAfterSwitch"] == 0
    assert out["t2Names"] == ["beta_only.py"]


def test_path_links_long_dotless_token_no_redos() -> None:
    out = _run_node(
        _TREE_SHIM + f"import {{ linkifyInlineCodePaths }}\n"
        f"  from '{_STATIC}path_links.js';\n"
        "const t0 = Date.now();\n"
        "const { root: r1 } = makeCode(fakeDoc, './' + 'A'.repeat(3000));\n"
        "const { root: r2 } = makeCode(fakeDoc, './' + 'B'.repeat(60000));\n"
        "linkifyInlineCodePaths(r1, fakeDoc);\n"
        "linkifyInlineCodePaths(r2, fakeDoc);\n"
        "const ms = Date.now() - t0;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  ms, b1: countTag(r1, 'button'), b2: countTag(r2, 'button'),\n"
        "  intact: r1.textContent.length === 3002 && r2.textContent.length === 60002,\n"
        "}));"
    )
    assert out["b1"] == 0
    assert out["b2"] == 0
    assert out["intact"] is True
    assert out["ms"] < 500


def test_code_viewer_jumps_to_line_1200_beyond_first_page() -> None:
    out = _run_node(
        f"import {{ CodeViewerController }} from '{_STATIC}code_viewer.js';\n"
        "const fetched = [];\n"
        "const api = {\n"
        "  file: async (path, opt) => {\n"
        "    fetched.push(opt.offset);\n"
        "    const total = 2000;\n"
        "    const start = opt.offset;\n"
        "    const lines = Array.from({length: Math.min(500, total - start + 1)}, (_, i) => `line ${start + i}`);\n"
        "    return { available: true, path, lang: 'python', lines, total_lines: total, next_offset: start + lines.length <= total ? start + lines.length : null, truncated: start + lines.length <= total };\n"
        "  },\n"
        "};\n"
        "const root = fakeDoc.createElement('div');\n"
        "const cv = new CodeViewerController(fakeDoc, root, { api });\n"
        "await cv.openPath('big.py', { line: 1200 });\n"
        "const targetRow = root.querySelectorAll('.cv-line').find((r) => r.getAttribute('data-line') === '1200');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  fetched, renderedCount: root.querySelectorAll('.cv-line').length,\n"
        "  has1200: Boolean(targetRow), selected: targetRow?.classList.contains('is-selected') || false,\n"
        "}));"
    )
    assert out["fetched"][0] > 1, out
    assert out["has1200"] is True and out["selected"] is True, out


def test_changes_refresh_does_not_cancel_inflight_diff() -> None:
    out = _run_node(
        f"import {{ ChangesPanelController }} from '{_STATIC}changes_panel.js';\n"
        "let resolveDiff;\n"
        "const api = {\n"
        "  gitStatus: async () => ({ available: true, is_repo: true, files: [] }),\n"
        "  touched: async () => ({ files: [] }),\n"
        "  gitLog: async () => ({ commits: [] }),\n"
        "  gitDiff: () => new Promise((r) => { resolveDiff = r; }),\n"
        "};\n"
        "const root = fakeDoc.createElement('div');\n"
        "const panel = new ChangesPanelController(fakeDoc, root, { api });\n"
        "const pDiff = panel.openDiff('src/a.py');\n"
        "const pRefresh = panel.refresh();\n"
        "await pRefresh;\n"
        "resolveDiff({ available: true, patch: '@@ -1 +1 @@\\n-old\\n+new\\n', binary: false });\n"
        "await pDiff;\n"
        "process.stdout.write(JSON.stringify({ diffLoaded: Boolean(panel.diffData?.patch) }));"
    )
    assert out["diffLoaded"] is True, out


def test_palette_shift_tab_does_not_insert_file_ref() -> None:
    out = _run_node(
        f"import {{ CommandPalette }} from '{_STATIC}palette.js';\n"
        "let quoted = 0;\n"
        "const p = new CommandPalette(fakeDoc, makePaletteEls(), {\n"
        "  getContext: () => ({}),\n"
        "  fileItems: async () => ['src/a.py'],\n"
        "  quoteFile: () => { quoted += 1; },\n"
        "});\n"
        "p.open('files');\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "p.handleKey({ key: 'Tab', shiftKey: true, preventDefault() {} });\n"
        "process.stdout.write(JSON.stringify({ quoted }));"
    )
    assert out["quoted"] == 0, out


def test_file_tree_expand_ancestors_ignores_stale_response_after_reset() -> None:
    out = _run_node(
        f"import {{ FileTreeController }} from '{_STATIC}file_tree.js';\n"
        "let resolveTree;\n"
        "const api = { tree: () => new Promise((r) => { resolveTree = r; }) };\n"
        "const root = fakeDoc.createElement('div');\n"
        "const ft = new FileTreeController(fakeDoc, root, { api });\n"
        "ft.meta = { available: true };\n"
        "ft._renderAll();\n"
        "ft.setActivePath('src/deep/a.py');\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "ft.reset();\n"
        "resolveTree({ entries: [{ name: 'stale.py', path: 'src/stale.py', kind: 'file' }] });\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "process.stdout.write(JSON.stringify({ cacheSize: ft.cache.size }));"
    )
    assert out["cacheSize"] == 0, out


def test_workspace_file_cache_invalidated_on_turn_settle() -> None:
    out = _run_node(
        f"import {{ WorkspaceApiClient }} from '{_STATIC}workspace_api.js';\n"
        "let version = 1;\n"
        "const c = new WorkspaceApiClient(async () => ({\n"
        "  ok: true, json: async () => ({ available: true, lines: ['v' + version] }),\n"
        "}));\n"
        "c.setThread('web:1');\n"
        "const a = await c.file('src/a.py');\n"
        "version = 2;\n"
        "c.invalidate();\n"
        "const b = await c.file('src/a.py');\n"
        "process.stdout.write(JSON.stringify({ a: a.lines[0], b: b.lines[0] }));"
    )
    assert out["b"] == "v2", out


def test_rollback_modal_sets_app_inert_and_traps_tab() -> None:
    out = _run_node(
        f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        "const appEl = fakeDoc.getElementById('appView');\n"
        "appEl.inert = false;\n"
        "const overlay = fakeDoc.getElementById('wsRollbackOverlay');\n"
        "overlay.classList.add('hidden');\n"
        "const cancel = fakeDoc.getElementById('wsRollbackCancelBtn');\n"
        "const confirm = fakeDoc.getElementById('wsRollbackConfirmBtn');\n"
        "overlay.append(cancel, confirm);\n"
        "const drawer = new WorkspaceDrawerController(fakeDoc, { innerWidth: 1280 }, { api: {} });\n"
        "drawer.openRollbackConfirm('src/a.py');\n"
        "const inertOpen = appEl.inert;\n"
        "confirm.focus();\n"
        "let prevented = false;\n"
        "overlay.listeners.keydown({ key: 'Tab', shiftKey: false, preventDefault() { prevented = true; } });\n"
        "const wrappedToCancel = fakeDoc.activeElement === cancel;\n"
        "drawer._closeRollback();\n"
        "process.stdout.write(JSON.stringify({ inertOpen, prevented, wrappedToCancel, inertAfter: appEl.inert }));"
    )
    assert out["inertOpen"] is True and out["inertAfter"] is False, out
    assert out["prevented"] is True and out["wrappedToCancel"] is True, out


def test_app_escape_layering_cmd_p_gate_and_mobile_drawer_cleanup() -> None:
    out = _run_node(
        "import fs from 'node:fs';\n"
        f"const src = fs.readFileSync(new URL('app.js', {_STATIC!r}), 'utf8');\n"
        "const grab = (sig) => { const s = src.indexOf(sig); let d = 0, i = src.indexOf('{', s); for (; i < src.length; i++) { if (src[i] === '{') d++; else if (src[i] === '}' && --d === 0) return src.slice(s, i + 1); } throw new Error(sig); };\n"
        "const IDS = { appView: 'appView' };\n"
        "const byId = (doc, id) => doc.getElementById(id);\n"
        "const cls = new Function('byId', 'IDS', 'return class T {' +\n"
        "  grab('setMobilePage(page) {') + grab('syncInert() {') +\n"
        "  grab('canInterceptFileSearch() {') + grab('handleEscape() {') + '}');\n"
        "const Ctor = cls(byId, IDS);\n"
        "const order = [];\n"
        "const appEl = fakeDoc.getElementById('appView');\n"
        "appEl.dataset.mobilePage = 'chat';\n"
        "const app = new Ctor();\n"
        "app.doc = fakeDoc;\n"
        "app.isMobile = () => false;\n"
        "app.palette = { isOpen: () => true, backOrClose: () => order.push('palette'), close: () => order.push('palette') };\n"
        "app.dashboard = { isOpen: () => true, close: () => order.push('dashboard') };\n"
        "app.groupMenu = { isOpen: () => false };\n"
        "app.wsDrawer = { isRollbackOpen: () => false, isOpen: () => true, prepareFileSearch: () => true, isOverlayOpen: () => true, closeOverlay: () => order.push('drawer') };\n"
        "app.promptNav = { root: new FakeEl() };\n"
        "app.syncInert = () => {};\n"
        "app.handleEscape();\n"
        "const escOrder = [...order]; order.length = 0;\n"
        "app.dashboard.isOpen = () => false;\n"
        "const cmdPWhilePaletteOpen = app.canInterceptFileSearch();\n"
        "app.palette.isOpen = () => false;\n"
        "app.isMobile = () => true;\n"
        "appEl.dataset.mobilePage = 'sessions';\n"
        "const cmdPOnMobilePage = app.canInterceptFileSearch();\n"
        "appEl.dataset.mobilePage = 'chat';\n"
        "fakeDoc.getElementById('feed').inert = true;\n"
        "app.setMobilePage('dashboard');\n"
        "process.stdout.write(JSON.stringify({ order: escOrder, mobileClosedDrawer: order.includes('drawer'), cmdPWhilePaletteOpen, cmdPOnMobilePage, feedInertAfterMobileSwitch: fakeDoc.getElementById('feed').inert }));"
    )
    assert out["order"] == ["palette"], out
    assert out["cmdPWhilePaletteOpen"] is False, out
    assert out["cmdPOnMobilePage"] is False, out
    assert out["feedInertAfterMobileSwitch"] is False, out
    assert out["mobileClosedDrawer"] is True, out


def test_palette_workspace_mode_search_bind_and_auto_follow() -> None:
    out = _run_node(
        f"import {{ CommandPalette }} from '{_STATIC}palette.js';\n"
        "const overlay = new FakeEl();\n"
        "const input = new FakeEl();\n"
        "const list = new FakeEl();\n"
        "overlay.classList.add('hidden');\n"
        "const queries = [];\n"
        "const binds = [];\n"
        "const pal = new CommandPalette(fakeDoc, { overlay, input, list }, {\n"
        "  searchWorkspaces: async (q) => {\n"
        "    queries.push(q);\n"
        "    const all = [\n"
        "      { path: 'demo', name: 'demo', is_project: true },\n"
        "      { path: 'notes/sub', name: 'sub', is_project: false },\n"
        "    ];\n"
        "    return { available: true, results: q ? all.filter((r) => r.path.includes(q)) : all };\n"
        "  },\n"
        "  bindWorkspace: (p) => { binds.push(p); },\n"
        "  commands: () => [], sessionItems: () => [], refreshThreads: () => {},\n"
        "});\n"
        "pal.open('workspace');\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const initialLabels = pal.items.map((i) => i.label);\n"
        "const initialIndex = pal.index;\n"
        "await pal.searchWorkspaces('demo');\n"
        "const filtered = pal.items.map((i) => i.label);\n"
        "pal.handleKey({ key: 'Enter', preventDefault() {}, stopPropagation() {} });\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const closedAfterPick = !pal.isOpen();\n"
        "pal.open('workspace', { query: 'notes' });\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const seeded = { value: input.value, labels: pal.items.map((i) => i.label) };\n"
        "pal.items[0].run();\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "process.stdout.write(JSON.stringify({ queries, initialLabels, initialIndex, filtered, binds, closedAfterPick, seeded }));"
    )
    assert out["queries"][0] == ""
    assert "notes" in out["queries"]
    assert out["initialLabels"][0] == "自动跟随（清除显式绑定）"
    assert out["initialLabels"][1] == "demo"
    assert out["initialIndex"] == 1
    assert out["filtered"] == ["demo", "自动跟随（清除显式绑定）"]
    assert out["binds"] == ["demo", "notes/sub"]
    assert out["closedAfterPick"] is True
    assert out["seeded"]["value"] == "notes"
    assert out["seeded"]["labels"][0] == "notes/sub"
    assert out["seeded"]["labels"][-1] == "自动跟随（清除显式绑定）"


def test_slash_ws_opens_palette_and_binds_via_backend() -> None:
    out = _run_node(
        f"import {{ SlashCommandRouter }} from '{_STATIC}slash_commands.js';\n"
        "const events = [];\n"
        "const composer = {\n"
        "  setWorkspace: (v) => events.push('local:' + v),\n"
        "  focusWorkspace: () => events.push('focusWs'),\n"
        "};\n"
        "const router = new SlashCommandRouter(composer, {\n"
        "  openPalette: (mode, opts) => events.push({ mode, query: opts?.query ?? null }),\n"
        "  tryBindWorkspace: async (arg) => {\n"
        "    events.push('try:' + arg);\n"
        "    if (arg === '/abs/path/demo') return { ok: true, workspace: 'demo', followed: false };\n"
        "    if (arg === 'auto') return { ok: true, workspace: 'auto', followed: false };\n"
        "    return null;\n"
        "  },\n"
        "  notify: (m) => events.push('notify:' + m),\n"
        "  slashCommands: () => [],\n"
        "});\n"
        "const r1 = router.execute('/ws');\n"
        "const r2 = router.execute('/ws /abs/path/demo');\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const r3 = router.execute('/ws schoolwiki');\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const r4 = router.execute('/ws auto');\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "process.stdout.write(JSON.stringify({ r1, r2, r3, r4, events }));"
    )
    assert [out["r1"], out["r2"], out["r3"], out["r4"]] == ["handled"] * 4
    ev = out["events"]
    assert not any(isinstance(e, str) and e.startswith("local:") for e in ev)
    assert {"mode": "workspace", "query": None} in ev
    assert "notify:ws → demo" in ev
    assert {"mode": "workspace", "query": "schoolwiki"} in ev
    assert "notify:ws → schoolwiki" not in ev
    assert "notify:ws → auto" in ev
    assert "notify:ws → 自动跟随" not in ev


def test_workspace_drawer_probes_meta_when_unbound_and_recovers() -> None:
    out = _run_node(
        f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        "const body = fakeDoc.createElement('div');\n"
        "body.className = 'studio-body';\n"
        "fakeDoc.querySelector = (sel) => sel === '.studio-body' ? body : null;\n"
        "fakeDoc.getElementById('wsDrawer');\n"
        "fakeDoc.getElementById('wsRollbackOverlay').classList.add('hidden');\n"
        "let currentWs = '';\n"
        "const metaCalls = [];\n"
        "let treeLoads = 0;\n"
        "const api = {\n"
        "  threadKey: 'web:t1', setThread() {}, invalidate() { metaCalls.push('invalidate'); },\n"
        "  meta: async (opt = {}) => {\n"
        "    metaCalls.push(Boolean(opt.refresh));\n"
        "    return currentWs\n"
        "      ? { available: true, followed: true, workspace: currentWs, root_name: currentWs, active_dir: '', git: { is_repo: true } }\n"
        "      : { available: false, reason: 'workspace_not_set' };\n"
        "  },\n"
        "  tree: async () => { treeLoads += 1; return { entries: [] }; },\n"
        "  file: async () => ({ available: true, path: 'a.py', lines: [], total_lines: 0 }),\n"
        "  gitStatus: async () => ({ available: true, is_repo: true, files: [] }),\n"
        "  touched: async () => ({ files: [] }),\n"
        "  gitLog: async () => ({ commits: [] }),\n"
        "};\n"
        "const followed = [];\n"
        "let explicitSets = 0;\n"
        "const composer = {\n"
        "  workspace: '',\n"
        "  setWorkspace() { explicitSets += 1; },\n"
        "  followedWorkspace: '',\n"
        "  setFollowedWorkspace(n) { if (n !== this.followedWorkspace) { this.followedWorkspace = n; followed.push(n); } },\n"
        "};\n"
        "const drawer = new WorkspaceDrawerController(fakeDoc, { innerWidth: 1920 }, { api, composer });\n"
        "drawer.setThread('web:t1');\n"
        "await new Promise((r) => setTimeout(r, 10));\n"
        "const before = { avail: drawer._wsAvailable, previewBtnHidden: fakeDoc.getElementById('wsPreviewBindBtn').classList.contains('hidden') };\n"
        "currentWs = 'demo';\n"
        "drawer.onStepTools({ step: 1, tools: [{ name: 'write', done: true, ws: { op: 'write', path: 'demo/a.py' } }] }, {});\n"
        "drawer.onTurnSettled();\n"
        "await new Promise((r) => setTimeout(r, 30));\n"
        "const after = { avail: drawer._wsAvailable, followed: drawer._wsFollowed, ws: drawer._wsWorkspace };\n"
        "drawer.openTab('files');\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "const loadsAfterDemo = treeLoads;\n"
        "currentWs = 'demo';\n"
        "drawer.onStepTools({ step: 2, tools: [{ name: 'write', done: true, ws: { op: 'write', path: 'demo/b.py' } }] }, {});\n"
        "drawer.onTurnSettled();\n"
        "await new Promise((r) => setTimeout(r, 30));\n"
        "const loadsSameRoot = treeLoads;\n"
        "currentWs = 'other';\n"
        "drawer.onStepTools({ step: 3, tools: [{ name: 'write', done: true, ws: { op: 'write', path: 'other/c.py' } }] }, {});\n"
        "drawer.onTurnSettled();\n"
        "await new Promise((r) => setTimeout(r, 30));\n"
        "const afterSwitchProj = { ws: drawer._wsWorkspace, loads: treeLoads };\n"
        "drawer.resetForLogout();\n"
        "process.stdout.write(JSON.stringify({ before, after, loadsAfterDemo, loadsSameRoot, afterSwitchProj, metaCalls, followed, explicitSets }));"
    )
    assert out["before"] == {"avail": False, "previewBtnHidden": False}
    assert out["after"] == {"avail": True, "followed": True, "ws": "demo"}
    assert out["loadsSameRoot"] == out["loadsAfterDemo"]
    assert out["afterSwitchProj"]["ws"] == "other"
    assert out["afterSwitchProj"]["loads"] > out["loadsSameRoot"]
    assert out["explicitSets"] == 0
    assert out["followed"] == ["demo", "other"]


def _extract_app_methods(*signatures: str) -> str:
    from pathlib import Path as _P

    src = (_P(__file__).resolve().parents[1] / "src/nika/web/static/app.js").read_text(
        encoding="utf-8"
    )
    chunks = []
    for sig in signatures:
        start = src.index(sig)
        i = src.index(") {", start) + 1
        depth = 0
        for j in range(i, len(src)):
            if src[j] == "{":
                depth += 1
            elif src[j] == "}":
                depth -= 1
                if depth == 0:
                    chunks.append(src[start : j + 1])
                    break
    return "\n".join(chunks)


def test_app_bind_workspace_single_refresh_and_thread_switch_race() -> None:
    import json

    methods = _extract_app_methods(
        "async bindWorkspace(", "async tryBindWorkspace("
    )
    out = _run_node(
        "const methods = " + json.dumps(methods) + ";\n"
        "const Ctor = new Function('return class T {\\n' + methods + '\\n}')();\n"
        "let cur = 'web:t1';\n"
        "let release; const gate = new Promise((r) => { release = r; });\n"
        "const events = [];\n"
        "const app = new Ctor();\n"
        "app.nav = { get curThread() { return cur; } };\n"
        "app.wsApi = { setThread() {}, setWorkspace: async () => { await gate; return { ok: true, status: 200, data: { available: true, followed: false, workspace: 'demo' } }; } };\n"
        "app.composer = { workspace: '', followedWorkspace: '', setWorkspace(v, opt) { this.workspace = v; events.push(['setWorkspace', v, opt?.notify]); }, setFollowedWorkspace(v) { this.followedWorkspace = v; } };\n"
        "app.model = { byKey: new Map([['web:t1', { workspace: null }], ['web:t2', { workspace: null }]]) };\n"
        "app.wsDrawer = { applyWorkspaceMeta() { events.push(['applyMeta']); }, onWorkspaceChanged() { events.push(['onWsChanged']); } };\n"
        "app.feed = { appendSystem(m) { events.push(['sys', m]); } };\n"
        "const p1 = app.bindWorkspace('demo');\n"
        "release();\n"
        "const r1 = await p1;\n"
        "const afterNormal = { r1, events: [...events], t1ws: app.model.byKey.get('web:t1').workspace };\n"
        "events.length = 0;\n"
        "let release2; const gate2 = new Promise((r) => { release2 = r; });\n"
        "app.wsApi.setWorkspace = async () => { await gate2; return { ok: true, status: 200, data: { available: true, followed: false, workspace: 'other' } }; };\n"
        "const p2 = app.bindWorkspace('other');\n"
        "cur = 'web:t2';\n"
        "release2();\n"
        "const r2 = await p2;\n"
        "process.stdout.write(JSON.stringify({ afterNormal, r2, eventsAfterRace: events, composerWs: app.composer.workspace, t2ws: app.model.byKey.get('web:t2').workspace }));"
    )
    assert out["afterNormal"]["r1"] == {
        "ok": True,
        "workspace": "demo",
        "followed": False,
    }
    assert out["afterNormal"]["events"] == [
        ["setWorkspace", "demo", False],
        ["applyMeta"],
        ["onWsChanged"],
        ["sys", "ws → demo"],
    ]
    assert out["afterNormal"]["t1ws"] == "demo"
    assert out["r2"] is None
    assert out["eventsAfterRace"] == []
    assert out["composerWs"] == "demo"
    assert out["t2ws"] is None


def test_drawer_set_thread_syncs_meta_on_closed_drawer() -> None:
    out = _run_node(
        f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        "fakeDoc.getElementById('wsDrawer');\n"
        "fakeDoc.getElementById('wsRollbackOverlay').classList.add('hidden');\n"
        "let metaCalls = 0;\n"
        "const api = {\n"
        "  threadKey: '', setThread(tk) { this.threadKey = tk; }, invalidate() {},\n"
        "  meta: async () => { metaCalls += 1; return { available: true, followed: true, workspace: 'demo', root_name: 'demo' }; },\n"
        "};\n"
        "const followed = [];\n"
        "const composer = { workspace: '', setWorkspace() { throw new Error('must not write explicit ws'); }, setFollowedWorkspace: (n) => followed.push(n) };\n"
        "const drawer = new WorkspaceDrawerController(fakeDoc, { innerWidth: 1280 }, { api, composer });\n"
        "drawer.setThread('web:closed');\n"
        "await new Promise((r) => setTimeout(r, 10));\n"
        "drawer.resetForLogout();\n"
        "process.stdout.write(JSON.stringify({ metaCalls, followed, isOpen: drawer.isOpen() }));"
    )
    assert out["isOpen"] is False
    assert out["metaCalls"] == 1
    assert out["followed"] == ["demo"]


def test_file_tree_and_changes_empty_state_offer_workspace_picker() -> None:
    out = _run_node(
        _TREE_SHIM +
        f"import {{ FileTreeController }} from '{_STATIC}file_tree.js';\n"
        f"import {{ ChangesPanelController }} from '{_STATIC}changes_panel.js';\n"
        "let clicks = 0;\n"
        "const onBindWorkspace = () => { clicks += 1; };\n"
        "const api = {\n"
        "  meta: async () => ({ available: false, reason: 'workspace_not_set' }),\n"
        "  gitStatus: async () => ({ available: false, reason: 'workspace_not_set' }),\n"
        "  touched: async () => ({ files: [] }),\n"
        "  gitLog: async () => ({ commits: [] }),\n"
        "};\n"
        "const ftRoot = new FakeEl();\n"
        "const ft = new FileTreeController(fakeDoc, ftRoot, { api, onBindWorkspace });\n"
        "await ft.loadRoot();\n"
        "const chgRoot = new FakeEl();\n"
        "const chg = new ChangesPanelController(fakeDoc, chgRoot, { api, onBindWorkspace });\n"
        "await chg.refresh();\n"
        "const ftBtns = collectByAttr(ftRoot, 'data-ft-bind-ws');\n"
        "const chgBtns = collectByAttr(chgRoot, 'data-chg-bind-ws');\n"
        "const ftText = ftRoot.textContent;\n"
        "const chgText = chgRoot.textContent;\n"
        "ftRoot.listeners.click({ target: { closest: (s) => s === '[data-ft-bind-ws]' ? ftBtns[0] : null } });\n"
        "chgRoot.listeners.click({ target: { closest: (s) => s === '[data-chg-bind-ws]' ? chgBtns[0] : null } });\n"
        "process.stdout.write(JSON.stringify({ ftBtns: ftBtns.length, chgBtns: chgBtns.length, ftText, chgText, clicks }));"
    )
    assert out["ftBtns"] == 1
    assert out["chgBtns"] == 1
    assert "搜索文件夹" in out["ftText"]
    assert "搜索文件夹" in out["chgText"]
    assert out["clicks"] == 2


def test_code_viewer_gutter_drag_prev_window_and_chunked_reload() -> None:
    out = _run_node(
        f"import {{ CodeViewerController }} from '{_STATIC}code_viewer.js';\n"
        "const limits = [];\n"
        "const total = 1200;\n"
        "const api = {\n"
        "  file: async (path, opt = {}) => {\n"
        "    const offset = Number(opt.offset) || 1;\n"
        "    const limit = Number(opt.limit) || 500;\n"
        "    limits.push(limit);\n"
        "    const count = Math.max(0, Math.min(limit, total - offset + 1));\n"
        "    const lines = Array.from({ length: count }, (_, i) => 'line ' + String(offset + i));\n"
        "    return { available: true, path, offset, lines, total_lines: total, next_offset: offset + count - 1 < total ? offset + count : null, truncated: offset + count - 1 < total };\n"
        "  },\n"
        "};\n"
        "const root = fakeDoc.createElement('div');\n"
        "const cv = new CodeViewerController(fakeDoc, root, { api });\n"
        "await cv.openPath('big.py', { line: 800 });\n"
        "const firstLoaded = cv.state.firstLine;\n"
        "const hasPrevBtn = root.textContent.includes('加载前面内容');\n"
        "const footerText = root.textContent.includes('已显示第');\n"
        "const notClaimedAll = !root.textContent.includes('已显示全部');\n"
        "await cv._loadPreviousWindow();\n"
        "const afterPrevFirst = cv.state.firstLine;\n"
        "const afterPrevCount = cv.state.lines.length;\n"
        "await cv.reloadActive({ preserveView: true });\n"
        "const maxLimit = Math.max(...limits);\n"
        "const countAfterReload = cv.state.lines.length;\n"
        "const beforeMoreScroll = 420; root.querySelector('.cv-body').scrollTop = beforeMoreScroll;\n"
        "await cv._loadMore();\n"
        "const countAfterMore = cv.state.lines.length;\n"
        "const scrollAfterMore = root.querySelector('.cv-body').scrollTop;\n"
        "cv._render(cv._gen);\n"
        "const rows = root.querySelectorAll('.cv-line');\n"
        "const rowFor = (n) => rows.find((r) => Number(r.getAttribute('data-line')) === n);\n"
        "const r10 = rowFor(760);\n"
        "const r15 = rowFor(765);\n"
        "fakeDoc.elementFromPoint = () => r15.querySelector('.cv-code');\n"
        "let captured = false;\n"
        "r10.querySelector('.cv-ln').setPointerCapture = () => { captured = true; };\n"
        "root.listeners.pointerdown({ target: r10.querySelector('.cv-ln'), pointerId: 1 });\n"
        "root.listeners.pointermove({ target: r10.querySelector('.cv-ln'), clientX: 30, clientY: 120, pointerId: 1 });\n"
        "root.listeners.pointerup({});\n"
        "process.stdout.write(JSON.stringify({ firstLoaded, hasPrevBtn, footerText, notClaimedAll, afterPrevFirst, afterPrevCount, maxLimit, countAfterReload, countAfterMore, scrollAfterMore, captured, sel: [cv.state.selStart, cv.state.selEnd] }));"
    )
    assert out["firstLoaded"] == 700
    assert out["hasPrevBtn"] is True
    assert out["footerText"] is True
    assert out["notClaimedAll"] is True
    assert out["afterPrevFirst"] == 200
    assert out["afterPrevCount"] == 1000
    assert out["maxLimit"] <= 500
    assert out["countAfterReload"] == 1000
    assert out["countAfterMore"] == 1001
    assert out["scrollAfterMore"] == 420
    assert out["captured"] is False
    assert out["sel"] == [760, 765]


def test_composer_commit_workspace_opens_palette_instead_of_localstorage() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const composer = makeComposer(ComposerController);\n"
        "const calls = [];\n"
        "composer.hooks.openPalette = (mode, opts) => calls.push([mode, opts?.query]);\n"
        "composer.wsInput.value = 'demo';\n"
        "composer.commitWorkspace();\n"
        "process.stdout.write(JSON.stringify({ calls, ws: composer.workspace, stored: localStorage.getItem('nika-ws') }));"
    )
    assert out["calls"] == [["workspace", "demo"]]
    assert out["ws"] == ""
    assert not out["stored"]


def test_drawer_worktree_browse_lock_and_iframe_kept_across_tabs() -> None:
    out = _run_node(
        f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        "const body = fakeDoc.createElement('div');\n"
        "body.className = 'studio-body';\n"
        "fakeDoc.querySelector = (sel) => sel === '.studio-body' ? body : null;\n"
        "fakeDoc.getElementById('wsDrawer');\n"
        "fakeDoc.getElementById('wsRollbackOverlay').classList.add('hidden');\n"
        "const targets = [];\n"
        "const wt = { available: true, path: '/wt/demo-abcd', name: 'demo-abcd', branch: 'nika/demo-abcd' };\n"
        "const api = {\n"
        "  threadKey: 'web:t1', browseTarget: '',\n"
        "  setThread() {}, invalidate() {},\n"
        "  setBrowseTarget(p) { this.browseTarget = p; targets.push(p); },\n"
        "  meta: async () => ({ available: true, followed: true, workspace: 'demo', browse_target: api.browseTarget ? 'worktree' : 'workspace', worktree: wt, git: { is_repo: true } }),\n"
        "  tree: async () => ({ entries: [] }),\n"
        "  gitStatus: async () => ({ available: true, is_repo: true, files: [] }),\n"
        "  gitCard: async () => ({ available: true, browse_target: 'worktree', base_ref: 'main', files: [{ path: 'feat.py', status: 'A' }], commits: [{ subject: 'add feat' }] }),\n"
        "  gitDiff: async (path, opt) => ({ available: true, patch: '@@ -0,0 +1 @@\\n+feat', scope: opt?.scope }),\n"
        "  touched: async () => ({ files: [] }),\n"
        "  gitLog: async () => ({ commits: [] }),\n"
        "  fetchRaw: async () => ({ ok: true, status: 200, text: '<!doctype html><p>hi</p>' }),\n"
        "  file: async () => ({ available: true, path: 'a.py', lines: [], total_lines: 0 }),\n"
        "};\n"
        "const drawer = new WorkspaceDrawerController(fakeDoc, { innerWidth: 1920 }, { api });\n"
        "drawer.setThread('web:t1');\n"
        "await new Promise((r) => setTimeout(r, 15));\n"
        "const barText1 = drawer.browseBar?.textContent || '';\n"
        "drawer.setBrowseMode('worktree');\n"
        "await new Promise((r) => setTimeout(r, 15));\n"
        "const lockedTarget = api.browseTarget;\n"
        "drawer.onStepTools({ step: 2, tools: [{ name: 'write', done: true, ws: { op: 'write', path: 'other/a.py' } }] }, { taskId: 't1' });\n"
        "drawer.onTurnSettled('t1');\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "const afterWriteTarget = api.browseTarget;\n"
        "const afterWriteMode = drawer._browseMode;\n"
        "drawer.openTab('changes');\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "const chgText = fakeDoc.getElementById('wsPaneChanges').textContent;\n"
        "await drawer.changes.openDiff('feat.py', { scope: 'card' });\n"
        "const diffChip = chgText.includes('本卡净改动');\n"
        "await drawer.openPreviewPath('index.html');\n"
        "const findFrame = (el) => el.tagName === 'IFRAME' ? el : (el.children || []).map(findFrame).find(Boolean);\n"
        "const frameBefore = findFrame(fakeDoc.getElementById('wsArtifactPreview'));\n"
        "drawer._activateTab('files');\n"
        "drawer._activateTab('preview');\n"
        "const frameAfter = findFrame(fakeDoc.getElementById('wsArtifactPreview'));\n"
        "drawer.setBrowseMode('auto');\n"
        "const resetTarget = api.browseTarget;\n"
        "drawer.resetForLogout();\n"
        "process.stdout.write(JSON.stringify({ barText1, lockedTarget, afterWriteTarget, afterWriteMode, diffChip, sameFrame: Boolean(frameBefore) && frameBefore === frameAfter, resetTarget }));"
    )
    assert "副本 · demo-abcd" in out["barText1"]
    assert out["lockedTarget"] == "/wt/demo-abcd"
    assert out["afterWriteTarget"] == "/wt/demo-abcd"
    assert out["afterWriteMode"] == "worktree"
    assert out["diffChip"] is True
    assert out["sameFrame"] is True
    assert out["resetTarget"] == ""


def test_turn_artifacts_card_aggregates_doc_writes() -> None:
    out = _run_node(
        f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        f"import {{ TurnView }} from '{_STATIC}turn_view.js';\n"
        "fakeDoc.getElementById('wsDrawer');\n"
        "fakeDoc.getElementById('wsRollbackOverlay').classList.add('hidden');\n"
        "const api = {\n"
        "  threadKey: 'web:t1', setThread() {}, invalidate() {},\n"
        "  meta: async () => ({ available: true, workspace: 'demo' }),\n"
        "  touched: async (_seq, checkPaths) => ({ files: (checkPaths || []).filter((p) => p !== 'outside.md').map((p) => ({ path: p, exists: true, last_seq: 10, ops: { write: 1, edit: 0 } })) }),\n"
        "};\n"
        "const drawer = new WorkspaceDrawerController(fakeDoc, { innerWidth: 1280 }, { api });\n"
        "const view = new TurnView(fakeDoc, fakeDoc.createElement('div'), 't1', {});\n"
        "const opened = [];\n"
        "drawer.onTurnArtifacts = (taskId, paths) => view.renderArtifacts(paths, { onPreview: (p) => opened.push(['preview', p]), onPopout: (p) => opened.push(['popout', p]) });\n"
        "drawer.onStepTools({ step: 1, tools: [\n"
        "  { name: 'write', done: true, ws: { op: 'write', path: 'report.html' } },\n"
        "  { name: 'write', done: true, ws: { op: 'write', path: 'notes.md' } },\n"
        "  { name: 'edit', done: true, ws: { op: 'write', path: 'chart.svg' } },\n"
        "  { name: 'write', done: true, ws: { op: 'write', path: 'app.py' } },\n"
        "  { name: 'write', done: true, ws: { op: 'write', path: 'outside.md' } },\n"
        "] }, { taskId: 't1', specialist: 'coder', seq: 10 });\n"
        "drawer.onTurnSettled('t1');\n"
        "await new Promise((r) => setTimeout(r, 15));\n"
        "const cardText = view.artifactsEl?.textContent || '';\n"
        "const buttons = [];\n"
        "const walk = (el) => { if (el.tagName === 'BUTTON') buttons.push(el); (el.children || []).forEach(walk); };\n"
        "walk(view.artifactsEl || fakeDoc.createElement('div'));\n"
        "buttons[0]?.onclick?.();\n"
        "buttons[1]?.onclick?.();\n"
        "drawer.resetForLogout();\n"
        "process.stdout.write(JSON.stringify({ cardText, opened, btnCount: buttons.length }));"
    )
    assert "本轮产物 (3)" in out["cardText"]
    assert "report.html" in out["cardText"]
    assert "notes.md" in out["cardText"]
    assert "chart.svg" in out["cardText"]
    assert "app.py" not in out["cardText"]
    assert "outside.md" not in out["cardText"]
    assert out["btnCount"] == 6
    assert out["opened"] == [["preview", "report.html"], ["popout", "report.html"]]


def test_turn_artifacts_requires_completed_current_turn_writes() -> None:
    out = _run_node(
        f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        "fakeDoc.getElementById('wsDrawer');\n"
        "fakeDoc.getElementById('wsRollbackOverlay').classList.add('hidden');\n"
        "const emitted = [];\n"
        "const touchedCalls = [];\n"
        "const api = {\n"
        "  threadKey: 'web:t1', setThread() {}, invalidate() {},\n"
        "  meta: async () => ({ available: true, workspace: 'demo' }),\n"
        "  touched: async (afterSeq, checkPaths) => {\n"
        "    touchedCalls.push(afterSeq);\n"
        "    // Simulate historical files existing on disk; only turn-4 d.md has write ops >= 40.\n"
        "    return { files: (checkPaths || []).map((p) => ({\n"
        "      path: p, exists: true,\n"
        "      last_seq: p === 'd.md' ? 41 : p === 'a.html' ? 10 : 5,\n"
        "      ops: p === 'd.md' ? { write: 1, edit: 1 } : { write: 1, edit: 0 },\n"
        "    })) };\n"
        "  },\n"
        "};\n"
        "const drawer = new WorkspaceDrawerController(fakeDoc, { innerWidth: 1280 }, { api });\n"
        "drawer.onTurnArtifacts = (taskId, paths) => emitted.push([taskId, paths]);\n"
        "drawer.onStepTools({ step: 1, tools: [{ name: 'write', done: true, edit: { path: 'a.html' } }] }, { taskId: 'turn1', seq: 10 });\n"
        "drawer.onTurnSettled('turn1');\n"
        "await new Promise((r) => setTimeout(r, 10));\n"
        "// Turn 2: pure Q&A (no completed writes) + late settled event without seq evidence.\n"
        "drawer.onStepTools({ step: 1, tools: [{ name: 'bash', done: true, ws: { op: 'bash', cwd: '/demo' } }] }, { taskId: 'turn2', seq: 20 });\n"
        "drawer.onTurnSettled('turn2');\n"
        "drawer.onTurnSettled('');\n"
        "drawer.onTurnSettled('historical_turn');\n"
        "await new Promise((r) => setTimeout(r, 10));\n"
        "// Turn 3: streaming (not done) + failed write -> must not surface old files.\n"
        "drawer.onStepTools({ step: 1, tools: [\n"
        "  { name: 'write', done: false, ws: { op: 'write', path: 'old.html' } },\n"
        "  { name: 'write', done: true, is_error: true, ws: { op: 'write', path: 'fail.md' } },\n"
        "] }, { taskId: 'turn3', seq: 30 });\n"
        "drawer.onTurnSettled('turn3');\n"
        "await new Promise((r) => setTimeout(r, 10));\n"
        "// Turn 4: completed write + edit of d.md deduped into one entry.\n"
        "drawer.onStepTools({ step: 1, tools: [{ name: 'write', done: true, edit: { path: 'd.md' } }] }, { taskId: 'turn4', seq: 40 });\n"
        "drawer.onStepTools({ step: 2, tools: [{ name: 'edit', done: true, edit: { path: 'd.md' } }] }, { taskId: 'turn4', seq: 41 });\n"
        "drawer.onTurnSettled('turn4');\n"
        "await new Promise((r) => setTimeout(r, 10));\n"
        "drawer.resetForLogout();\n"
        "process.stdout.write(JSON.stringify({ emitted, touchedCalls }));"
    )
    assert out["emitted"] == [
        ["turn1", [{"path": "a.html", "target": ""}]],
        ["turn4", [{"path": "d.md", "target": ""}]],
    ]
    assert out["touchedCalls"] == [9, 39]
