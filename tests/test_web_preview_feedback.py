"""Behavioral tests for HTML preview element picking and opt-in error-to-draft."""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import subprocess
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_bridge_hash_pinned_and_sandboxed_html_csp_modes() -> None:
    out = _run_node(
        f"import crypto from 'node:crypto';\n"
        f"import {{ PREVIEW_BRIDGE_SCRIPT, PREVIEW_BRIDGE_SHA256, buildPreviewBridgeCsp }} from '{_STATIC}preview_feedback.js';\n"
        f"import {{ buildSandboxedHtml }} from '{_STATIC}artifact_preview.js';\n"
        "const digest = crypto.createHash('sha256').update(PREVIEW_BRIDGE_SCRIPT, 'utf8').digest('base64');\n"
        'const raw = \'<!doctype html><html><head><meta http-equiv="refresh" content="0"><title>T</title></head><body><button id="go">Go</button></body></html>\';\n'
        "const off = buildSandboxedHtml(raw, { allowScripts: false });\n"
        "const scripts = buildSandboxedHtml(raw, { allowScripts: true, bridge: { channel: '0123456789abcdef0123456789abcdef', picker: false } });\n"
        "const pickerOnly = buildSandboxedHtml(raw, { allowScripts: false, bridge: { channel: '0123456789abcdef0123456789abcdef', picker: true } });\n"
        'const cspOf = (h) => decodeURIComponent(h.match(/Content-Security-Policy" content="([^"]+)"/)[1].replace(/&#39;/g, "\'").replace(/&quot;/g, \'"\'));\n'
        "process.stdout.write(JSON.stringify({\n"
        "  digest, expected: PREVIEW_BRIDGE_SHA256,\n"
        "  hasCloseScript: PREVIEW_BRIDGE_SCRIPT.includes('</script'),\n"
        "  offCsp: cspOf(off), scriptsCsp: cspOf(scripts), pickCsp: cspOf(pickerOnly),\n"
        "  offHasBridge: off.includes('nika-preview-channel'),\n"
        "  scriptsHasBridge: scripts.includes('nika-preview-channel') && scripts.includes('data-picker=\"0\"'),\n"
        "  pickHasBridge: pickerOnly.includes('nika-preview-channel') && pickerOnly.includes('data-picker=\"1\"'),\n"
        "  cspCount: pickerOnly.split('http-equiv=\"Content-Security-Policy\"').length - 1,\n"
        "  refreshStripped: !pickerOnly.includes('http-equiv=\"refresh\"'),\n"
        "}));"
    )
    assert out["digest"] == out["expected"]
    assert out["hasCloseScript"] is False
    assert "script-src" not in out["offCsp"]
    assert out["offHasBridge"] is False
    assert "script-src 'unsafe-inline'" in out["scriptsCsp"]
    assert out["scriptsHasBridge"] is True
    assert out["pickCsp"].endswith(
        "script-src 'sha256-" + out["expected"] + "'"
    )
    assert "script-src 'unsafe-inline'" not in out["pickCsp"]
    assert "style-src 'unsafe-inline'" in out["pickCsp"]
    assert out["pickHasBridge"] is True
    assert out["cspCount"] == 1
    assert out["refreshStripped"] is True


def test_bridge_message_validation_and_draft_formatting() -> None:
    out = _run_node(
        f"import {{ parsePreviewBridgeMessage, findUniqueIdLine, formatElementPickDraft, formatPreviewErrorsDraft }} from '{_STATIC}preview_feedback.js';\n"
        "const win = {}; const other = {}; const channel = '0123456789abcdef0123456789abcdef';\n"
        "const ctx = { expectedSource: win, actualSource: win, channel };\n"
        "const base = { source: 'nika-preview', channel, type: 'pick', tag: 'BUTTON', selector: 'button.cta', id: 'save-btn', text: '  立即\\n  保存  ', extra: 'ignored' };\n"
        "const ok = parsePreviewBridgeMessage(base, ctx);\n"
        "const badSource = parsePreviewBridgeMessage(base, { ...ctx, actualSource: other });\n"
        "const badChannel = parsePreviewBridgeMessage({ ...base, channel: 'wrong-channel-0123456789' }, ctx);\n"
        "const badTag = parsePreviewBridgeMessage({ ...base, tag: '<img>' }, ctx);\n"
        "const huge = parsePreviewBridgeMessage({ source: 'nika-preview', channel, type: 'error', message: 'x'.repeat(1000), line: 42.9, col: -5 }, ctx);\n"
        'const src = \'<html>\\n<body>\\n  <button id="save-btn">Save</button>\\n  <i id="dup"></i><i id="dup"></i>\\n</body>\\n</html>\';\n'
        "process.stdout.write(JSON.stringify({\n"
        "  ok, badSource, badChannel, badTag, huge,\n"
        "  lineUnique: findUniqueIdLine(src, 'save-btn'),\n"
        "  lineDup: findUniqueIdLine(src, 'dup'),\n"
        "  lineMissing: findUniqueIdLine(src, 'nope'),\n"
        "  fileDraft: formatElementPickDraft(ok, { path: 'web/home.html', isFile: true, sourceText: src }),\n"
        "  snippetDraft: formatElementPickDraft({ ...ok, id: '' }, { name: 'snippet.html', isFile: false }),\n"
        "  errDraft: formatPreviewErrorsDraft([huge, { message: 'second', line: 9 }], { path: 'web/app.html', isFile: true }),\n"
        "}));"
    )
    assert out["ok"] == {
        "type": "pick",
        "tag": "button",
        "selector": "button.cta",
        "id": "save-btn",
        "text": "立即 保存",
    }
    assert out["badSource"] is None
    assert out["badChannel"] is None
    assert out["badTag"] is None
    assert len(out["huge"]["message"]) == 300
    assert out["huge"]["line"] == 42
    assert out["huge"]["col"] == 0
    assert out["lineUnique"] == 3
    assert out["lineDup"] == 0
    assert out["lineMissing"] == 0
    assert (
        out["fileDraft"]
        == '修改 `web/home.html#L3` 中的 `button.cta`（可见文字："立即 保存"）：'
    )
    assert "无工作区文件路径" in out["snippetDraft"]
    assert "`snippet.html`" in out["snippetDraft"]
    assert "`web/app.html`" in out["errDraft"]
    assert "2. second（第 9 行）" in out["errDraft"]


def test_controller_picker_switch_and_draft_preservation() -> None:
    out = _run_node(
        f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        "const sent = [];\n"
        "const drafts = { 'web:t1': '已有草稿：调整配色 ', 'web:t2': '另一会话草稿' };\n"
        "let curThread = 'web:t1';\n"
        "const composer = {\n"
        "  input: { get value() { return drafts[curThread]; }, selectionStart: drafts[curThread].length, selectionEnd: drafts[curThread].length, setRangeText(t, s, e) { drafts[curThread] = drafts[curThread].slice(0, s) + t + drafts[curThread].slice(e); } },\n"
        "  insertTextAtCursor(snippet) {\n"
        "    const el = this.input; const cur = el.value;\n"
        "    const pad = cur && !cur.endsWith(' ') && !cur.endsWith('\\n') ? ' ' : '';\n"
        "    el.setRangeText(pad + snippet, cur.length, cur.length);\n"
        "  },\n"
        "  focus() {},\n"
        "};\n"
        "const files = {\n"
        "  'pages/home.html': '<!doctype html><html><body>\\n<h1 id=\"title\">首页</h1>\\n<button class=\"cta\">开始</button>\\n</body></html>',\n"
        "  'pages/other.html': '<html><body><p>第二页</p></body></html>',\n"
        "  'notes.md': '# 笔记',\n"
        "};\n"
        "const api = {\n"
        "  threadKey: curThread,\n"
        "  setThread(tk) { this.threadKey = tk; curThread = tk; },\n"
        "  invalidate() {},\n"
        "  fetchRaw: async (p) => files[p] !== undefined ? { ok: true, status: 200, etag: '1', text: files[p] } : { ok: false, status: 404, error: 'file_not_found' },\n"
        "  rawUrl: (p) => '/raw/' + p,\n"
        "};\n"
        "const host = fakeDoc.createElement('div');\n"
        "fakeDoc.getElementById = (id) => id === 'wsArtifactPreview' ? host : null;\n"
        "const drawer = new WorkspaceDrawerController(fakeDoc, { innerWidth: 1600 }, { api, composer });\n"
        "drawer.activeTab = 'preview';\n"
        "drawer.composer = composer;\n"
        "const pv = drawer.preview;\n"
        "const frameOf = () => {\n"
        "  let found = null;\n"
        "  const walk = (e) => { if (e.tagName === 'IFRAME') found = e; (e.children || []).forEach(walk); };\n"
        "  walk(host); return found;\n"
        "};\n"
        "await pv.openPath('pages/home.html');\n"
        "const initialSandbox = frameOf().getAttribute('sandbox');\n"
        "const initialPickHidden = pv.pickBtn.classList.contains('hidden');\n"
        "pv.togglePicker();\n"
        "const f1 = frameOf();\n"
        "f1.contentWindow = {};\n"
        "const ch1 = pv._channel;\n"
        "const pickSandbox = f1.getAttribute('sandbox');\n"
        "const pickSrcdoc = f1.getAttribute('srcdoc');\n"
        "const scriptsStillOff = pv.state.allowScripts;\n"
        "// Wrong source window is ignored.\n"
        "pv._onBridgeMessage({ source: {}, data: { source: 'nika-preview', channel: ch1, type: 'pick', tag: 'p', selector: 'p', text: 'spoof' } });\n"
        "const afterSpoof = drafts['web:t1'];\n"
        "// Real pick from the live frame.\n"
        "pv._onBridgeMessage({ source: f1.contentWindow, data: { source: 'nika-preview', channel: ch1, type: 'pick', tag: 'h1', id: 'title', selector: 'h1#title', text: '首页' } });\n"
        "const afterPick = drafts['web:t1'];\n"
        "const pickBarNote = pv.feedbackText.textContent;\n"
        "// Blank / input click degrades without polluting draft.\n"
        "pv._onBridgeMessage({ source: f1.contentWindow, data: { source: 'nika-preview', channel: ch1, type: 'pick-empty' } });\n"
        "const afterEmpty = drafts['web:t1'];\n"
        "const emptyNote = pv.feedbackText.textContent;\n"
        "// Switch artifact: stale messages from old frame are dropped and picker resets.\n"
        "await pv.openPath('pages/other.html');\n"
        "pv._onBridgeMessage({ source: f1.contentWindow, data: { source: 'nika-preview', channel: ch1, type: 'pick', tag: 'p', selector: 'p', text: 'late' } });\n"
        "const afterSwitch = {\n"
        "  picker: pv.state.picker,\n"
        "  sandbox: frameOf().getAttribute('sandbox'),\n"
        "  hasBridge: frameOf().getAttribute('srcdoc').includes('nika-preview-channel'),\n"
        "  draft: drafts['web:t1'],\n"
        "};\n"
        "// Snippet has no reliable file path: explicit degradation in draft.\n"
        "pv.openSnippet({ name: 'card.html', lang: 'html', text: '<button class=\"buy\">Buy</button>' });\n"
        "pv.togglePicker();\n"
        "const fs = frameOf();\n"
        "fs.contentWindow = {};\n"
        "pv._onBridgeMessage({ source: fs.contentWindow, data: { source: 'nika-preview', channel: pv._channel, type: 'pick', tag: 'button', selector: 'button.buy', text: 'Buy' } });\n"
        "const snippetDraft = drafts['web:t1'];\n"
        "// Runtime errors only enter draft on explicit user action.\n"
        "await pv.openPath('pages/home.html');\n"
        "pv.toggleScripts();\n"
        "const fe = frameOf();\n"
        "fe.contentWindow = {};\n"
        "pv._onBridgeMessage({ source: fe.contentWindow, data: { source: 'nika-preview', channel: pv._channel, type: 'error', message: 'ReferenceError: missingFn is not defined', line: 7, col: 3 } });\n"
        "const errBar = pv.feedbackText.textContent;\n"
        "const draftBeforeAttach = drafts['web:t1'];\n"
        "pv.attachErrorsToDraft();\n"
        "const draftAfterAttach = drafts['web:t1'];\n"
        "// Thread switch clears preview and never touches another session's draft.\n"
        "drawer.setThread('web:t2');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  initialSandbox, initialPickHidden, pickSandbox, scriptsStillOff,\n"
        "  pickHasHashCsp: pickSrcdoc.includes('sha256-') && !pickSrcdoc.includes(\"script-src &#39;unsafe-inline&#39;\"),\n"
        "  afterSpoof, afterPick, pickBarNote, afterEmpty, emptyNote,\n"
        "  afterSwitch, snippetDraft, errBar, draftBeforeAttach, draftAfterAttach,\n"
        "  afterThreadState: pv.state, t2Draft: drafts['web:t2'], sent,\n"
        "}));"
    )
    assert out["initialSandbox"] == ""
    assert out["initialPickHidden"] is False
    assert out["pickSandbox"] == "allow-scripts"
    assert out["scriptsStillOff"] is False
    assert out["pickHasHashCsp"] is True
    assert out["afterSpoof"] == "已有草稿：调整配色 "
    assert out["afterPick"] == (
        '已有草稿：调整配色 修改 `pages/home.html#L2` 中的 `h1#title`（可见文字："首页"）：'
    )
    assert "已带入草稿" in out["pickBarNote"]
    assert out["afterEmpty"] == out["afterPick"]
    assert "未定位到可修改的页面元素" in out["emptyNote"]
    assert out["afterSwitch"]["picker"] is False
    assert out["afterSwitch"]["sandbox"] == ""
    assert out["afterSwitch"]["hasBridge"] is False
    assert out["afterSwitch"]["draft"] == out["afterPick"]
    assert "无工作区文件路径" in out["snippetDraft"]
    assert "button.buy" in out["snippetDraft"]
    assert "ReferenceError: missingFn is not defined" in out["errBar"]
    assert out["draftBeforeAttach"] == out["snippetDraft"]
    assert out["draftAfterAttach"].startswith(out["snippetDraft"])
    assert (
        "请排查并修复以下预览报错（`pages/home.html`）"
        in out["draftAfterAttach"]
    )
    assert (
        "1. ReferenceError: missingFn is not defined（第 7 行）"
        in out["draftAfterAttach"]
    )
    assert out["afterThreadState"] is None
    assert out["t2Draft"] == "另一会话草稿"
    assert out["sent"] == []


def _find_chrome() -> str:
    for cand in (
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/opt/homebrew/bin/chromium",
    ):
        if Path(cand).exists():
            return cand
    return ""


@pytest.mark.skipif(not _find_chrome(), reason="headless Chrome unavailable")
def test_real_chrome_picker_and_switching_artifacts(tmp_path: Path) -> None:
    asyncio.run(_run_real_chrome_picker_flow(tmp_path))


async def _mouse_click(cdp: Any, x: float, y: float) -> None:
    await cdp.cmd(
        "Input.dispatchMouseEvent",
        {"type": "mouseMoved", "x": x, "y": y, "buttons": 0},
    )
    await cdp.cmd(
        "Input.dispatchMouseEvent",
        {
            "type": "mousePressed",
            "x": x,
            "y": y,
            "button": "left",
            "buttons": 1,
            "clickCount": 1,
        },
    )
    await cdp.cmd(
        "Input.dispatchMouseEvent",
        {
            "type": "mouseReleased",
            "x": x,
            "y": y,
            "button": "left",
            "buttons": 0,
            "clickCount": 1,
        },
    )


def _write_fixture_site(site: Path) -> None:
    site.mkdir()
    (site / "plain.html").write_text(
        "<!doctype html><html><head><style>body{margin:0;font:16px sans-serif}"
        "</style></head><body>\n"
        '<h1 id="hero-title" style="margin:16px">季度概览</h1>\n'
        '<button class="cta primary" '
        'style="position:fixed;left:40px;top:80px;width:140px;height:44px">'
        "立即开始</button>\n"
        '<input id="secret" value="do-not-collect-me" '
        'style="position:fixed;left:40px;top:160px;width:140px;height:32px">\n'
        "<script>parent.postMessage('plain-doc-script-ran', '*');</script>\n"
        "</body></html>",
        encoding="utf-8",
    )
    (site / "broken.html").write_text(
        "<!doctype html><html><body>"
        '<h2 style="position:fixed;left:40px;top:80px;'
        'width:160px;height:44px;margin:0">报错页</h2>'
        "<script>setTimeout(() => { throw new Error('preview exploded'); }, 20);"
        "Promise.reject(new Error('async exploded'));</script>"
        "</body></html>",
        encoding="utf-8",
    )
    (site / "second.html").write_text(
        "<!doctype html><html><body><p>第二页内容</p></body></html>",
        encoding="utf-8",
    )


_MOUNT_HARNESS_JS = r"""(async () => {
  const { WorkspaceApiClient } = await import('/static/workspace_api.js');
  const { WorkspaceDrawerController } =
    await import('/static/workspace_drawer.js');
  const api = new WorkspaceApiClient(window.fetch.bind(window));
  api.setThread('web:pick');
  const host = document.createElement('div');
  host.style.cssText = 'position:fixed;left:0;top:0;width:800px;height:600px;'
    + 'z-index:99999;background:#fff;display:flex;flex-direction:column;';
  document.body.appendChild(host);
  const origGet = document.getElementById.bind(document);
  const local = new Map();
  for (const id of ['wsArtifactPreview', 'wsFileTree', 'wsCodeViewer', 'wsPaneChanges']) {
    const e = document.createElement('div');
    local.set(id, e);
    host.appendChild(e);
  }
  local.get('wsArtifactPreview').style.cssText =
    'flex:1;display:flex;flex-direction:column;min-height:0;';
  document.getElementById = (id) => local.get(id) || origGet(id);
  const composer = {
    input: document.createElement('textarea'),
    insertTextAtCursor(snippet) {
      const el = this.input;
      const cur = el.value;
      const pad = cur && !cur.endsWith(' ') && !cur.endsWith('\n') ? ' ' : '';
      el.setRangeText(pad + snippet, cur.length, cur.length, 'end');
    },
    focus() {},
  };
  document.body.appendChild(composer.input);
  const drawer = new WorkspaceDrawerController(
    document, window, { api, composer }
  );
  document.getElementById = origGet;
  drawer.activeTab = 'preview';
  drawer.composer = composer;
  window.__pv = drawer.preview;
  window.__composer = composer;
  window.__docScriptRan = false;
  window.addEventListener('message', (ev) => {
    if (ev.data === 'plain-doc-script-ran') window.__docScriptRan = true;
  });
  composer.input.value = '已有意见：改成圆角 ';
  await window.__pv.openPath('plain.html');
  return true;
})()"""


async def _frame_origin(page_eval: Any) -> tuple[float, float]:
    rect = await page_eval(
        "(() => { const r = window.__pv._frame.getBoundingClientRect();"
        " return { x: r.left, y: r.top }; })()"
    )
    return float(rect["x"]), float(rect["y"])


async def _assert_static_picking(page_eval: Any, wait_js: Any, cdp: Any) -> str:
    await page_eval(_MOUNT_HARNESS_JS)
    await wait_js("Boolean(window.__pv._frame)")
    before = await page_eval(
        "({ sandbox: window.__pv._frame.getAttribute('sandbox'),"
        " draft: window.__composer.input.value })"
    )
    assert before["sandbox"] == ""
    assert before["draft"] == "已有意见：改成圆角 "

    # Enable picking; document scripts remain disabled.
    await page_eval("window.__pv.pickBtn.click(); true")
    picking = await page_eval(
        "({ sandbox: window.__pv._frame.getAttribute('sandbox'),"
        " allowScripts: window.__pv.state.allowScripts,"
        " csp: window.__pv._frame.getAttribute('srcdoc').slice(0, 420) })"
    )
    assert picking["sandbox"] == "allow-scripts"
    assert picking["allowScripts"] is False
    assert "sha256-" in picking["csp"]
    assert "script-src &#39;unsafe-inline&#39;" not in picking["csp"]

    await wait_js(
        "window.__pv._bridgeReady === true && window.__pv._pickerAck === true"
    )
    await page_eval(
        "new Promise((r) => requestAnimationFrame("
        "() => requestAnimationFrame(() => setTimeout(r, 30))))"
    )
    await cdp.cmd("Page.captureScreenshot", {"format": "jpeg", "quality": 20})
    assert await page_eval("window.__docScriptRan") is False
    fx, fy = await _frame_origin(page_eval)

    # Real click on the CTA button appends minimal selector + text + path.
    await _mouse_click(cdp, fx + 110, fy + 102)
    await wait_js(
        "window.__composer.input.value.includes('button.cta.primary')"
    )
    after_pick = await page_eval(
        "({ draft: window.__composer.input.value,"
        " note: window.__pv.feedbackText.textContent })"
    )
    assert after_pick["draft"] == (
        "已有意见：改成圆角 修改 `plain.html` 中的 "
        '`button.cta.primary`（可见文字："立即开始"）：'
    )
    assert "已带入草稿" in after_pick["note"]

    # Input values are never collected; picking an input degrades explicitly.
    await _mouse_click(cdp, fx + 110, fy + 176)
    await wait_js(
        "window.__pv.feedbackText.textContent.includes('未定位到可修改的页面元素')"
    )
    assert (
        await page_eval("window.__composer.input.value") == after_pick["draft"]
    )

    # Unique element id resolves to an exact source line.
    await _mouse_click(cdp, fx + 60, fy + 32)
    await wait_js("window.__composer.input.value.includes('plain.html#L2')")
    draft_with_h1 = await page_eval("window.__composer.input.value")
    assert (
        '`plain.html#L2` 中的 `h1#hero-title`（可见文字："季度概览"）'
        in draft_with_h1
    )
    return str(draft_with_h1)


async def _assert_esc_switch_and_errors(
    page_eval: Any, wait_js: Any, cdp: Any, draft_with_h1: str
) -> None:
    # Esc exits picker (even from the composer) and restores sandbox="".
    await page_eval("window.__composer.input.focus(); true")
    for evt_type in ("rawKeyDown", "keyUp"):
        await cdp.cmd(
            "Input.dispatchKeyEvent",
            {
                "type": evt_type,
                "key": "Escape",
                "code": "Escape",
                "windowsVirtualKeyCode": 27,
                "nativeVirtualKeyCode": 27,
            },
        )
    await wait_js(
        "window.__pv.state.picker === false"
        " && window.__pv._frame.getAttribute('sandbox') === ''"
    )

    # Switching artifacts resets picking and keeps the zero-script sandbox.
    await page_eval("window.__pv.openPath('second.html'); true")
    await wait_js(
        "window.__pv.state?.path === 'second.html' && Boolean(window.__pv._frame)"
    )
    switched = await page_eval(
        "({ picker: window.__pv.state.picker,"
        " sandbox: window.__pv._frame.getAttribute('sandbox'),"
        " srcdoc: window.__pv._frame.getAttribute('srcdoc') })"
    )
    assert switched["picker"] is False
    assert switched["sandbox"] == ""
    assert "nika-preview-channel" not in switched["srcdoc"]
    assert await page_eval("window.__composer.input.value") == draft_with_h1

    # Runtime errors appear in the bar and enter the draft only on user click.
    await page_eval("window.__pv.openPath('broken.html'); true")
    await wait_js(
        "window.__pv.state?.path === 'broken.html' && Boolean(window.__pv._frame)"
    )
    await page_eval("window.__pv.toggleScripts(); true")
    await wait_js("(window.__pv.state?.errors || []).length >= 2")
    draft_before_err = await page_eval("window.__composer.input.value")
    assert "preview exploded" not in draft_before_err
    assert "async exploded" not in draft_before_err

    # With scripts already enabled, toggling picker reuses the live iframe.
    await page_eval(
        "window.__beforeLive = window.__pv._frame; window.__pv.pickBtn.click(); true"
    )
    await wait_js(
        "window.__pv.state.picker === true && window.__pv._pickerAck === true"
    )
    assert await page_eval("window.__pv._frame === window.__beforeLive") is True
    await page_eval(
        "new Promise((r) => requestAnimationFrame("
        "() => requestAnimationFrame(() => setTimeout(r, 30))))"
    )
    await cdp.cmd("Page.captureScreenshot", {"format": "jpeg", "quality": 20})
    bx, by = await _frame_origin(page_eval)
    await _mouse_click(cdp, bx + 100, by + 100)
    await wait_js("window.__composer.input.value.includes('h2')")
    await page_eval("window.__pv.pickBtn.click(); true")

    await page_eval(
        "window.__pv.feedbackActions.querySelector('[data-ap-send-errors]').click();"
        " true"
    )
    draft_after_err = await page_eval("window.__composer.input.value")
    assert draft_after_err.startswith(draft_with_h1)
    assert "preview exploded" in draft_after_err
    assert "async exploded" in draft_after_err
    assert "`broken.html`" in draft_after_err


async def _run_real_chrome_picker_flow(tmp_path: Path) -> None:
    import httpx
    import uvicorn
    import websockets

    from nika.storage.db import NikaLedger
    from nika.web.auth import SingleUserAuth
    from nika.web.http_app import HttpDaemonDeps, create_http_app
    from tests.test_dashboard import _CdpClient

    _write_fixture_site(tmp_path / "site")
    ledger = NikaLedger(tmp_path / "picker.db")
    await ledger.set_thread_workspace("web:pick", "site")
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
    try:
        ws_url = await _wait_devtools_ws(profile, server)
        port_line = ws_url.split("127.0.0.1:", 1)[1].split("/", 1)[0]
        async with httpx.AsyncClient() as hc:
            tabs = (
                await hc.get(f"http://127.0.0.1:{port_line}/json/list")
            ).json()
        page_ws_url = next(
            t["webSocketDebuggerUrl"] for t in tabs if t.get("type") == "page"
        )
        async with websockets.connect(
            page_ws_url, max_size=32 * 1024 * 1024
        ) as ws:
            cdp = _CdpClient(ws)

            async def page_eval(expr: str) -> Any:
                res = await cdp.cmd(
                    "Runtime.evaluate",
                    {
                        "expression": expr,
                        "returnByValue": True,
                        "awaitPromise": True,
                    },
                )
                if "exceptionDetails" in res:
                    raise AssertionError(
                        f"Browser JS error: {res['exceptionDetails']}"
                    )
                return res.get("result", {}).get("value")

            async def wait_js(expr: str, tries: int = 120) -> Any:
                for _ in range(tries):
                    val = await page_eval(expr)
                    if val:
                        return val
                    await asyncio.sleep(0.05)
                raise AssertionError(f"Timed out waiting for {expr}")

            await cdp.cmd("Page.enable")
            await cdp.cmd(
                "Page.navigate", {"url": f"http://127.0.0.1:{port}/#web%3Apick"}
            )
            await wait_js("document.readyState === 'complete'")
            login = await page_eval(
                "(async () => { const r = await fetch('/auth/login', {"
                " method: 'POST', headers: {'Content-Type':'application/json'},"
                " body: JSON.stringify({password:'pw'}) }); return r.status; })()"
            )
            assert login == 200
            await cdp.cmd("Page.reload")
            await wait_js("document.readyState === 'complete'")
            draft_with_h1 = await _assert_static_picking(
                page_eval, wait_js, cdp
            )
            await _assert_esc_switch_and_errors(
                page_eval, wait_js, cdp, draft_with_h1
            )
    finally:
        server.should_exit = True
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)
        await asyncio.wait_for(serve_task, timeout=5)
        await ledger.close()


async def _wait_devtools_ws(profile: Path, server: Any) -> str:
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
    for _ in range(100):
        if server.started:
            return ws_url
        await asyncio.sleep(0.05)
    raise AssertionError("uvicorn server did not start")
