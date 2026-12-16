"""Behavioral regression tests for diff line annotations and tool-card line jumps."""

from __future__ import annotations

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_diff_line_annotations_batch_into_draft_scoped_by_thread_and_repo() -> None:
    out = _run_node(
        f"import {{ ChangesPanelController }} from '{_STATIC}changes_panel.js';\n"
        f"import {{ DiffAnnotationStore }} from '{_STATIC}diff_annotations.js';\n"
        "const scope = { tk: 'web:t1', repo: 'demo' };\n"
        "const sent = [];\n"
        "let postCalls = 0;\n"
        "const composer = {\n"
        "  input: { value: '' },\n"
        "  insertTextAtCursor(t) { this.input.value += (this.input.value ? '\\n' : '') + t; },\n"
        "  focus() {},\n"
        "  async postMessage() { postCalls += 1; return { accepted: true }; },\n"
        "};\n"
        "const patch = '@@ -10,3 +10,4 @@\\n context line ten\\n-old line eleven\\n+new line eleven\\n+added line twelve\\n';\n"
        "const api = {\n"
        "  threadKey: 'web:t1', browseTarget: '',\n"
        "  gitStatus: async () => ({ available: true, is_repo: true, files: [] }),\n"
        "  touched: async () => ({ files: [] }),\n"
        "  gitLog: async () => ({ commits: [] }),\n"
        "  gitDiff: async () => ({ available: true, patch }),\n"
        "};\n"
        "const root = fakeDoc.createElement('div');\n"
        "const store = new DiffAnnotationStore();\n"
        "const panel = new ChangesPanelController(fakeDoc, root, {\n"
        "  api,\n"
        "  annotations: store,\n"
        "  getScopeKey: () => scope.tk + '\\0' + scope.repo,\n"
        "  onSendAnnotations: (text) => { sent.push(text); composer.insertTextAtCursor(text); composer.focus(); },\n"
        "});\n"
        "await panel.refresh();\n"
        "await panel.openDiff('src/a.py');\n"
        "const allBtns = () => { const out = []; const walk = (e) => { if (e.tagName === 'BUTTON') out.push(e); (e.children || []).forEach(walk); }; walk(root); return out; };\n"
        "const byAttr = (attr, val) => allBtns().find((b) => b.getAttribute(attr) !== null && (val === undefined || b.getAttribute(attr) === val));\n"
        "const findInput = () => { let hit = null; const walk = (e) => { if (e.tagName === 'TEXTAREA') hit = e; (e.children || []).forEach(walk); }; walk(root); return hit; };\n"
        "const click = (el, attr) => root.listeners.click({ target: { closest: (s) => s === '[' + attr + ']' ? el : null } });\n"
        "const addBtnNew = allBtns().find((b) => b.getAttribute('data-ann-toggle') !== null && b.getAttribute('data-ann-side') === 'new' && b.getAttribute('data-ann-code') === 'new line eleven');\n"
        "click(addBtnNew, 'data-ann-toggle');\n"
        "const ta1 = findInput();\n"
        "ta1.closest = (s) => s === '.diff-ann-input' ? ta1 : null;\n"
        "ta1.value = '需要判空';\n"
        "root.listeners.keydown({ target: ta1, key: 'Enter', shiftKey: false, preventDefault() {} });\n"
        "const addBtnOld = allBtns().find((b) => b.getAttribute('data-ann-toggle') !== null && b.getAttribute('data-ann-side') === 'old');\n"
        "click(addBtnOld, 'data-ann-toggle');\n"
        "findInput().value = '确认删除兜底？';\n"
        "click(byAttr('data-ann-save'), 'data-ann-save');\n"
        "const barBefore = root.textContent.includes('待发送批注 (2)');\n"
        "scope.tk = 'web:t2';\n"
        "panel.render();\n"
        "const otherThreadBar = root.textContent.includes('待发送批注');\n"
        "store.set('web:t2\\0demo', { path: 'src/z.py', line: 3, side: 'new', code: 'z', comment: '别动 t1' });\n"
        "scope.tk = 'web:t1';\n"
        "scope.repo = 'other-repo';\n"
        "panel.render();\n"
        "const otherRepoBar = root.textContent.includes('待发送批注');\n"
        "scope.repo = 'demo';\n"
        "panel.render();\n"
        "click(byAttr('data-ann-send-all'), 'data-ann-send-all');\n"
        "const barAfter = root.textContent.includes('待发送批注');\n"
        "const t2Left = store.list('web:t2\\0demo').length;\n"
        "process.stdout.write(JSON.stringify({ barBefore, otherThreadBar, otherRepoBar, barAfter, draft: composer.input.value, postCalls, sentCount: sent.length, t2Left }));"
    )
    assert out["barBefore"] is True
    assert out["otherThreadBar"] is False
    assert out["otherRepoBar"] is False
    assert out["barAfter"] is False
    assert out["postCalls"] == 0
    assert out["sentCount"] == 1
    assert out["t2Left"] == 1
    draft = out["draft"]
    assert "请处理以下代码批注（共 2 条）" in draft
    assert "`src/a.py#L11`" in draft
    assert "> new line eleven" in draft
    assert "批注：需要判空" in draft
    assert "（删除行 L11）" in draft
    assert "> old line eleven" in draft
    assert "批注：确认删除兜底？" in draft
    assert "别动 t1" not in draft


def test_tool_card_edit_hunk_links_jump_and_stale_ref_notice() -> None:
    out = _run_node(
        f"import {{ ToolCard }} from '{_STATIC}tool_cards.js';\n"
        f"import {{ CodeViewerController }} from '{_STATIC}code_viewer.js';\n"
        f"import {{ bindWorkspacePathLinks }} from '{_STATIC}path_links.js';\n"
        "const card = new ToolCard(fakeDoc);\n"
        "card.update({\n"
        "  name: 'edit', done: true,\n"
        "  edit: {\n"
        "    path: 'src/a.py', added_lines: 1, removed_lines: 1,\n"
        "    diff: '@@ -40,3 +40,3 @@\\n const before = 1;\\n-const oldVal = 2;\\n+const newVal = 3;\\n const after = 4;\\n',\n"
        "  },\n"
        "});\n"
        "const openLine = card.openBtn.getAttribute('data-ws-line');\n"
        "const openExpect = card.openBtn.getAttribute('data-ws-expect');\n"
        "card.setOpen(true);\n"
        "const collect = (el, attr, out = []) => { if (el.getAttribute && el.getAttribute(attr) !== null) out.push(el); (el.children || []).forEach((c) => collect(c, attr, out)); return out; };\n"
        "const hunkLinks = collect(card.body, 'data-ws-path').filter((el) => el.className === 'tool-card-hunk-link');\n"
        "const bashCard = new ToolCard(fakeDoc);\n"
        "bashCard.update({ name: 'bash', done: true, args_summary: 'pytest -q', output: 'ok' });\n"
        "bashCard.setOpen(true);\n"
        "const bashHunks = collect(bashCard.body, 'data-ws-path').length;\n"
        "const readCard = new ToolCard(fakeDoc);\n"
        "readCard.update({ name: 'read', done: true, args_summary: 'src/a.py', output: 'x' });\n"
        "readCard.setOpen(true);\n"
        "const readHunks = collect(readCard.body, 'data-ws-path').filter((el) => el.className === 'tool-card-hunk-link').length;\n"
        "let fileLines = Array.from({ length: 50 }, (_, i) => i === 39 ? 'const before = 1;' : 'line ' + String(i + 1));\n"
        "const api = { file: async (path, opt = {}) => { const off = Number(opt.offset) || 1; const lim = Number(opt.limit) || 500; return { available: true, path, offset: off, lines: off > fileLines.length ? [] : fileLines.slice(off - 1, off - 1 + lim), total_lines: fileLines.length }; } };\n"
        "const host = fakeDoc.createElement('div');\n"
        "host.appendChild(card.root);\n"
        "const cvRoot = fakeDoc.createElement('div');\n"
        "const cv = new CodeViewerController(fakeDoc, cvRoot, { api });\n"
        "bindWorkspacePathLinks(host, { onOpenPath: (p, opt) => cv.openPath(p, opt) });\n"
        "host.listeners.click({ target: { closest: (s) => s === '[data-ws-path]' ? hunkLinks[0] : null }, preventDefault() {} });\n"
        "await new Promise((r) => setTimeout(r, 5));\n"
        "const confirmed = { sel: cv.state.selStart, notice: cv._notice || '' };\n"
        "fileLines = Array.from({ length: 50 }, (_, i) => 'rewritten ' + String(i + 1));\n"
        "await cv.openPath('src/a.py', { line: 40, expect: 'const before = 1;' });\n"
        "const staleText = { sel: cv.state.selStart, notice: cv._notice || '', path: cv.state.path };\n"
        "await cv.openPath('src/a.py', { line: 900 });\n"
        "const outOfRange = { sel: cv.state.selStart, notice: cv._notice || '', loaded: cv.state.lines.length };\n"
        "process.stdout.write(JSON.stringify({ openLine, openExpect, hunkText: hunkLinks.map((b) => b.textContent), bashHunks, readHunks, confirmed, staleText, outOfRange }));"
    )
    assert out["openLine"] == "40"
    assert out["openExpect"] == "const before = 1;"
    assert out["hunkText"] == ["L40"]
    assert out["bashHunks"] == 0
    assert out["readHunks"] == 0
    assert out["confirmed"] == {"sel": 40, "notice": ""}
    assert out["staleText"]["path"] == "src/a.py"
    assert out["staleText"]["sel"] == 1
    assert "无法确认原行号" in out["staleText"]["notice"]
    assert out["outOfRange"]["sel"] == 1
    assert out["outOfRange"]["loaded"] == 50
    assert "超出当前文件范围" in out["outOfRange"]["notice"]


def test_unsaved_annotation_draft_survives_refresh_adjacent_click_and_scope_switch() -> None:
    out = _run_node(
        f"import {{ ChangesPanelController }} from '{_STATIC}changes_panel.js';\n"
        f"import {{ DiffAnnotationStore }} from '{_STATIC}diff_annotations.js';\n"
        "const scope = { tk: 'web:t1', repo: 'demo' };\n"
        "let sentCount = 0;\n"
        "const patch = '@@ -10,2 +10,3 @@\\n context line ten\\n+new line eleven\\n+added line twelve\\n';\n"
        "const api = {\n"
        "  threadKey: 'web:t1', browseTarget: '',\n"
        "  gitStatus: async () => ({ available: true, is_repo: true, files: [] }),\n"
        "  touched: async () => ({ files: [] }),\n"
        "  gitLog: async () => ({ commits: [] }),\n"
        "  gitDiff: async () => ({ available: true, patch }),\n"
        "  invalidate() {},\n"
        "};\n"
        "const root = fakeDoc.createElement('div');\n"
        "const panel = new ChangesPanelController(fakeDoc, root, {\n"
        "  api, annotations: new DiffAnnotationStore(),\n"
        "  getScopeKey: () => scope.tk + '\\0' + scope.repo,\n"
        "  onSendAnnotations: () => { sentCount += 1; },\n"
        "});\n"
        "await panel.refresh();\n"
        "await panel.openDiff('src/a.py');\n"
        "const allBtns = () => { const out = []; const walk = (e) => { if (e.tagName === 'BUTTON') out.push(e); (e.children || []).forEach(walk); }; walk(root); return out; };\n"
        "const annBtn = (code) => allBtns().find((b) => b.getAttribute('data-ann-toggle') !== null && b.getAttribute('data-ann-code') === code);\n"
        "const findInput = () => { let hit = null; const walk = (e) => { if (e.tagName === 'TEXTAREA') hit = e; (e.children || []).forEach(walk); }; walk(root); return hit; };\n"
        "const clickAnn = (el) => root.listeners.click({ target: { closest: (s) => s === '[data-ann-toggle]' ? el : null } });\n"
        "const pressKey = (ta, key) => { ta.closest = (s) => s === '.diff-ann-input' ? ta : null; root.listeners.keydown({ target: ta, key, shiftKey: false, preventDefault() {}, stopPropagation() {} }); };\n"
        "clickAnn(annBtn('new line eleven'));\n"
        "findInput().value = '草稿未保存-十一行';\n"
        "await panel.refresh({ force: true });\n"
        "await panel.openDiff('src/a.py');\n"
        "const afterRefresh = findInput()?.value;\n"
        "clickAnn(annBtn('added line twelve'));\n"
        "findInput().value = '十二行草稿';\n"
        "clickAnn(annBtn('new line eleven'));\n"
        "const backTo11 = findInput()?.value;\n"
        "scope.tk = 'web:t2'; scope.repo = 'other'; panel.render();\n"
        "await panel.openDiff('src/other.py');\n"
        "scope.tk = 'web:t1'; scope.repo = 'demo';\n"
        "await panel.openDiff('src/a.py');\n"
        "if (!findInput()) clickAnn(annBtn('new line eleven'));\n"
        "const afterScopeBack = findInput()?.value;\n"
        "pressKey(findInput(), 'Enter');\n"
        "clickAnn(annBtn('added line twelve'));\n"
        "const backTo12 = findInput()?.value;\n"
        "pressKey(findInput(), 'Escape');\n"
        "clickAnn(annBtn('added line twelve'));\n"
        "const afterEsc12 = findInput()?.value;\n"
        "process.stdout.write(JSON.stringify({ afterRefresh, backTo11, afterScopeBack, backTo12, afterEsc12, sentCount, savedCount: panel.annotations.list('web:t1\\0demo').length }));"
    )
    assert out["afterRefresh"] == "草稿未保存-十一行"
    assert out["backTo11"] == "草稿未保存-十一行"
    assert out["afterScopeBack"] == "草稿未保存-十一行"
    assert out["backTo12"] == "十二行草稿"
    assert out["afterEsc12"] == ""
    assert out["sentCount"] == 0
    assert out["savedCount"] == 1


def test_long_file_stale_anchor_opens_first_screen_and_race_safe() -> None:
    out = _run_node(
        f"import {{ CodeViewerController }} from '{_STATIC}code_viewer.js';\n"
        "const total = 2000;\n"
        "const lines = Array.from({ length: total }, (_, i) => 'line ' + String(i + 1));\n"
        "const calls = [];\n"
        "let releaseFirstScreen;\n"
        "const gate = new Promise((r) => { releaseFirstScreen = r; });\n"
        "let holdNextFirstScreen = false;\n"
        "const api = {\n"
        "  file: async (path, opt = {}) => {\n"
        "    const off = Number(opt.offset) || 1;\n"
        "    const lim = Number(opt.limit) || 500;\n"
        "    calls.push([path, off]);\n"
        "    if (holdNextFirstScreen && off === 1) { holdNextFirstScreen = false; await gate; }\n"
        "    const body = path === 'other.py' ? ['other 1', 'other 2', 'other 3', 'other 4', 'other 5'] : lines.slice(off - 1, off - 1 + lim);\n"
        "    return { available: true, path, offset: off, lines: body, total_lines: path === 'other.py' ? 5 : total, next_offset: off + body.length <= total ? off + body.length : null, truncated: off + body.length <= total };\n"
        "  },\n"
        "};\n"
        "const root = fakeDoc.createElement('div');\n"
        "const quoted = [];\n"
        "const cv = new CodeViewerController(fakeDoc, root, { api, onQuote: (r) => quoted.push(r) });\n"
        "await cv.openPath('big.py', { line: 1497, expect: 'OLD_ANCHOR_GONE' });\n"
        "const rows = root.querySelectorAll('.cv-line');\n"
        "const firstVisible = Number(rows[0]?.getAttribute('data-line') || 0);\n"
        "const selectedLines = rows.filter((r) => r.classList.contains('is-selected')).map((r) => Number(r.getAttribute('data-line')));\n"
        "root.listeners.click({ target: { closest: (s) => s === '[data-cv-quote]' ? {} : null } });\n"
        "const staleState = { firstLine: cv.state.firstLine, firstVisible, selectedLines, notice: cv._notice, footer: root.textContent.includes('已加载 500/2000 行'), quote: quoted[0] };\n"
        "holdNextFirstScreen = true;\n"
        "const slow = cv.openPath('big.py', { line: 1497, expect: 'OLD_ANCHOR_GONE' });\n"
        "await new Promise((r) => setTimeout(r, 5));\n"
        "await cv.openPath('other.py', { line: 5 });\n"
        "releaseFirstScreen();\n"
        "await slow;\n"
        "const afterRace = { path: cv.state.path, firstLine: cv.state.firstLine, sel: cv.state.selStart, notice: cv._notice };\n"
        "process.stdout.write(JSON.stringify({ calls, staleState, afterRace }));"
    )
    assert out["calls"][:2] == [["big.py", 1397], ["big.py", 1]]
    assert out["staleState"]["firstLine"] == 1
    assert out["staleState"]["firstVisible"] == 1
    assert out["staleState"]["selectedLines"] == [1]
    assert "无法确认原行号" in out["staleState"]["notice"]
    assert out["staleState"]["footer"] is True
    assert out["staleState"]["quote"] == "`big.py#L1`"
    assert out["afterRace"] == {"path": "other.py", "firstLine": 1, "sel": 5, "notice": ""}
