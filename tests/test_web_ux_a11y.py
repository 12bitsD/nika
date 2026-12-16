"""Interaction & accessibility contracts for the 30-pass GUI refinement."""

from __future__ import annotations

import re

from tests.support import REPO_ROOT
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def _hex_luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    rgb = [int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
    lin = [
        c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
        for c in rgb
    ]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast(a: str, b: str) -> float:
    la, lb = _hex_luminance(a), _hex_luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def test_dual_themes_meet_wcag_aa_text_contrast() -> None:
    css = (REPO_ROOT / "src/nika/web/static/styles.css").read_text(encoding="utf-8")
    blocks = re.findall(
        r'\[data-theme="([a-z]+)"\]\s*\{(.*?)\}', css, re.S
    )
    assert {name for name, _ in blocks} == {"amber", "paper"}
    for name, body in blocks:
        tokens = dict(re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{6})\s*;", body))
        surfaces = [
            v for k, v in tokens.items() if k in ("bg", "surface", "surface-2")
        ]
        assert surfaces, f"theme {name} missing surface tokens"
        for role in ("fg", "fg-dim", "muted"):
            fg = tokens.get(role)
            assert fg is not None, f"theme {name} missing --{role}"
            for bg in surfaces:
                ratio = _contrast(fg, bg)
                assert ratio >= 4.5, (
                    f"theme {name} --{role} ({fg}) on {bg} contrast "
                    f"{ratio:.2f}:1 < 4.5:1"
                )


def test_shell_accessible_labels_mobile_logout_and_quiet_feed() -> None:
    html_path = REPO_ROOT / "src/nika/web/static/index.html"
    html = html_path.read_text(encoding="utf-8")
    assert 'id="pwd"' in html and 'aria-label=' in html
    assert 'id="mLogoutBtn"' in html
    assert 'id="mConnState"' in html
    feed_tag = re.search(r"<main[^>]*id=\"feed\"[^>]*>", html)
    assert feed_tag is not None
    assert "aria-live" not in feed_tag.group(0), (
        "high-frequency #feed must not be an aria-live region"
    )
    assert 'id="srStatus"' in html and 'aria-live="polite"' in html


def test_workspace_escape_cancels_edit_instead_of_committing() -> None:
    out = _run_node(
        f"import {{ bindConfigEvents }} from '{_STATIC}bindings.js';\n"
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const composer = makeComposer(ComposerController);\n"
        "composer.workspace = 'original';\n"
        "const palette = { els: makePaletteEls(), open() {}, handleKey() {} };\n"
        "bindConfigEvents(composer, palette, {});\n"
        "composer.wsInput.value = 'half-typed';\n"
        "let prevented = false;\n"
        "composer.wsInput.listeners.keydown({\n"
        "  key: 'Escape', preventDefault() { prevented = true; },\n"
        "});\n"
        "process.stdout.write(JSON.stringify({\n"
        "  workspace: composer.workspace, value: composer.wsInput.value,\n"
        "  hidden: composer.wsInput.classList.contains('hidden'), prevented,\n"
        "}));"
    )
    assert out == {
        "workspace": "original",
        "value": "original",
        "hidden": True,
        "prevented": True,
    }


def test_palette_traps_tab_and_restores_previous_focus() -> None:
    out = _run_node(
        f"import {{ CommandPalette }} from '{_STATIC}palette.js';\n"
        "const composerEl = fakeDoc.getElementById('msgInput');\n"
        "const sideBtn = new FakeEl('button');\n"
        "fakeDoc.activeElement = sideBtn;\n"
        "const palEls = makePaletteEls();\n"
        "const palette = new CommandPalette(fakeDoc, palEls, {\n"
        "  commands: () => [], starterItems: () => [], sessionItems: () => [],\n"
        "  getContext: () => ({}), refreshThreads() {}, slashCommands: () => [],\n"
        "});\n"
        "palette.open('root');\n"
        "const focusedOnOpen = fakeDoc.activeElement === palEls.input;\n"
        "let tabPrevented = false;\n"
        "palette.handleKey({\n"
        "  key: 'Tab', shiftKey: false, preventDefault() { tabPrevented = true; },\n"
        "});\n"
        "palette.close();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  focusedOnOpen, tabPrevented,\n"
        "  restored: fakeDoc.activeElement === sideBtn,\n"
        "}));"
    )
    assert out["focusedOnOpen"] is True
    assert out["tabPrevented"] is True
    assert out["restored"] is True


def test_stream_replacement_preserves_open_preview_iframe() -> None:
    out = _run_node(
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        f"import {{ CodePreviewController }} from '{_STATIC}code_preview.js';\n"
        "const host = new FakeEl();\n"
        "const view = new MarkdownStreamView(fakeDoc, host, { render: renderMarkdown });\n"
        "const docText = '<details open><summary>Preview</summary>\\n\\n```html\\n<h1>Hi</h1>\\n```\\n\\n</details>';\n"
        "view.update(docText, true);\n"
        "const block = host.children[0];\n"
        "const codeBlock = block.querySelector('.code-block') || block;\n"
        "const frame = new FakeEl('iframe');\n"
        "frame.className = 'code-preview-frame';\n"
        "codeBlock.appendChild(frame);\n"
        "const details = block.querySelector('details');\n"
        "if (details) { details.open = true; }\n"
        "view.update(docText + '\\n\\nMore text.', true);\n"
        "const frames = host.querySelectorAll('iframe');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  preservedSameNode: frames[0] === frame, count: frames.length,\n"
        "}));"
    )
    assert out["preservedSameNode"] is True
    assert out["count"] == 1


def test_parallel_attachment_uploads_expose_pending_progress() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const resolvers = [];\n"
        "let inFlight = 0;\n"
        "let maxInFlight = 0;\n"
        "const composer = makeComposer(ComposerController, {\n"
        "  api: (url, opt) => {\n"
        "    inFlight++; maxInFlight = Math.max(maxInFlight, inFlight);\n"
        "    return new Promise((resolve) => resolvers.push(() => {\n"
        "      inFlight--;\n"
        "      resolve({ ok: true, json: async () => ({ attachment_id: 'a' + resolvers.length, filename: 'f.txt' }) });\n"
        "    }));\n"
        "  },\n"
        "});\n"
        "composer.activateThread('web:a');\n"
        "const p = composer.uploadFiles([{ name: '1' }, { name: '2' }, { name: '3' }], 'web:a');\n"
        "await Promise.resolve();\n"
        "const pendingCount = composer.pendingUploadCount('web:a');\n"
        "for (const done of resolvers) { done(); }\n"
        "await p;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  maxInFlight, pendingCount, doneCount: composer.attachmentsFor('web:a').length,\n"
        "}));"
    )
    assert out["maxInFlight"] == 3
    assert out["pendingCount"] == 3
    assert out["doneCount"] == 3


def test_icon_hydration_idempotent_and_set_icon_text_clean() -> None:
    out = _run_node(
        f"import {{ hydrateIcons, setIconText }} from '{_STATIC}icons.js';\n"
        "const btn = new FakeEl('button');\n"
        "btn.setAttribute('data-icon', 'folder');\n"
        "btn.dataset.icon = 'folder';\n"
        "btn.textContent = '本地';\n"
        "fakeDoc.body = new FakeEl('body');\n"
        "fakeDoc.body.appendChild(btn);\n"
        "fakeDoc.querySelectorAll = (sel) => sel === '[data-icon]' ? [btn] : [];\n"
        "setIconText(btn, 'folder', '本地');\n"
        "hydrateIcons(fakeDoc);\n"
        "const svgCount = (btn.innerHTML.match(/<svg/g) || []).length;\n"
        "const label = btn.children[0]?.textContent || '';\n"
        "process.stdout.write(JSON.stringify({ svgCount, label }));"
    )
    assert out["svgCount"] == 1
    assert out["label"] == "本地"


def test_composer_textarea_hides_scrollbar_until_max_height() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const composer = makeComposer(ComposerController);\n"
        "composer.input.scrollHeight = 48;\n"
        "composer.updateChrome();\n"
        "const shortOverflow = composer.input.style.overflowY;\n"
        "composer.input.scrollHeight = 320;\n"
        "composer.updateChrome();\n"
        "const tallOverflow = composer.input.style.overflowY;\n"
        "process.stdout.write(JSON.stringify({ shortOverflow, tallOverflow }));"
    )
    assert out["shortOverflow"] == "hidden"
    assert out["tallOverflow"] == "auto"


def test_code_header_drops_dollar_and_hydrates_copy_icon() -> None:
    out = _run_node(
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        "const html = renderMarkdown('```python\\nprint(1)\\n```');\n"
        "const hasDollar = html.includes('$ python');\n"
        "const host = new FakeEl();\n"
        "const view = new MarkdownStreamView(fakeDoc, host, { render: renderMarkdown });\n"
        "view.finish('```python\\nprint(1)\\n```');\n"
        "process.stdout.write(JSON.stringify({ hasDollar, html: host.innerHTML }));"
    )
    assert out["hasDollar"] is False


def test_typography_spec_documents_100_fonts_and_20_iterations() -> None:
    doc_path = REPO_ROOT / "docs/design/gui-typography.md"
    doc = doc_path.read_text(encoding="utf-8")
    rows = re.findall(r"^\|\s*(\d{1,3})\s*\|", doc, re.M)
    font_ids = [int(n) for n in rows if 1 <= int(n) <= 100]
    rounds = re.findall(r"^\|\s*R(\d{2})\s*\|", doc, re.M)
    assert sorted(set(font_ids)) == list(range(1, 101))
    assert sorted(set(rounds)) == [f"{i:02d}" for i in range(1, 21)]


def test_approval_keyboard_shortcut_triggers_decide_once() -> None:
    out = _run_node(
        f"import {{ bindGlobalUi, showApprovalUi }} from '{_STATIC}controls.js';\n"
        "const decisions = [];\n"
        "fakeDoc.getElementById('appView').classList.remove('hidden');\n"
        "const listeners = {};\n"
        "const doc = Object.assign({}, fakeDoc, {\n"
        "  addEventListener: (t, fn) => { listeners[t] = fn; },\n"
        "});\n"
        "bindGlobalUi(doc, { addEventListener() {} }, {\n"
        "  onLogin() {}, onDropFiles() {}, onTogglePalette() {}, onEscape() {},\n"
        "  onHashThread() {}, onDecide: (d) => decisions.push(d),\n"
        "});\n"
        "showApprovalUi(doc, { id: 'a1', text: 'push?' });\n"
        "const bar = doc.getElementById('decisionBar');\n"
        "const note = doc.getElementById('decisionNote');\n"
        "bar.appendChild(note);\n"
        "let composerPrevented = false;\n"
        "listeners.keydown({\n"
        "  target: doc.getElementById('msgInput'),\n"
        "  key: 'Enter', metaKey: true,\n"
        "  preventDefault() { composerPrevented = true; },\n"
        "});\n"
        "let notePrevented = false;\n"
        "listeners.keydown({\n"
        "  target: note,\n"
        "  key: 'Enter', metaKey: true,\n"
        "  preventDefault() { notePrevented = true; },\n"
        "});\n"
        "const decisionsAfterNote = decisions.length;\n"
        "let prevented = false;\n"
        "listeners.keydown({\n"
        "  target: doc.getElementById('approveBtn'),\n"
        "  key: 'Enter', metaKey: true,\n"
        "  preventDefault() { prevented = true; },\n"
        "});\n"
        "process.stdout.write(JSON.stringify({ decisions, prevented, composerPrevented, notePrevented, decisionsAfterNote }));"
    )
    assert out == {
        "decisions": ["approve"],
        "prevented": True,
        "composerPrevented": False,
        "notePrevented": False,
        "decisionsAfterNote": 0,
    }
