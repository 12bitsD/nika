"""Static frontend hygiene: export graph, dead aliases, and viewport-aware rendering."""

from __future__ import annotations

import re

from tests.support import REPO_ROOT
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node

EXPORT_RE = re.compile(
    r"export\s+(?:async\s+)?(?:function|class|const|let)\s+([A-Za-z0-9_]+)"
)
DEAD_SYMBOLS = ("CONTROL_PATH", "staleLinks")


def test_static_modules_have_no_unused_exports_or_dead_aliases() -> None:
    static = REPO_ROOT / "src/nika/web/static"
    files = sorted(static.glob("*.js"))
    sources = {p.name: p.read_text(encoding="utf-8") for p in files}
    test_files = sorted((REPO_ROOT / "tests").glob("*.py"))
    test_src = "\n".join(p.read_text(encoding="utf-8") for p in test_files)
    for dead in DEAD_SYMBOLS:
        for name, src in sources.items():
            assert not re.search(r"\b" + dead + r"\b", src), (
                f"dead compatibility symbol {dead} still present in {name}"
            )
    for name, src in sources.items():
        others = "\n".join(v for k, v in sources.items() if k != name)
        for symbol in EXPORT_RE.findall(src):
            imported = bool(
                re.search(
                    r"import\s*\{[^}]*\b" + re.escape(symbol) + r"\b[^}]*\}",
                    others,
                    re.S,
                )
            )
            pattern = r"\b" + re.escape(symbol) + r"\b"
            tested = bool(re.search(pattern, test_src))
            assert imported or tested, (
                f"unused export {name}:{symbol} (not imported by app or tests)"
            )


def test_navigator_renders_only_active_viewport_thread_list() -> None:
    out = _run_node(
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        "const rendered = [];\n"
        "const model = {\n"
        "  threads: [], byKey: new Map(), select() {}, titleFor: () => 't',\n"
        "};\n"
        "const nav = new ThreadNavigator('web:a', {\n"
        "  doc: fakeDoc, model,\n"
        "  isMobile: () => true,\n"
        "  sidebar: { renderContainer: (box) => rendered.push(box.id) },\n"
        "  feed: { turns: new Map(), activeTasks: new Set(), approvalId: '' },\n"
        "});\n"
        "nav.renderLists();\n"
        "process.stdout.write(JSON.stringify(rendered));"
    )
    assert out == ["mThreadList"]


def test_sidebar_delegates_row_activation_for_click_enter_and_space() -> None:
    out = _run_node(
        f"import {{ SidebarView, ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        "const model = new ThreadListModel();\n"
        "model.setThreads([\n"
        "  { thread_key: 'web:1', source: 'web', title: 'First', updated_at: '' },\n"
        "]);\n"
        "const view = new SidebarView(fakeDoc, model);\n"
        "const box = new FakeEl();\n"
        "const picked = [];\n"
        "view.renderContainer(box, '', (tk) => picked.push(tk));\n"
        "const row = box.children[0];\n"
        "const rowHasOwnHandlers = Boolean(row.onclick || row.onkeydown);\n"
        "const fireKey = (key) => {\n"
        "  let prevented = false;\n"
        "  box.listeners.keydown({\n"
        "    target: row, key, preventDefault: () => { prevented = true; },\n"
        "  });\n"
        "  return prevented;\n"
        "};\n"
        "box.listeners.click({ target: row.children[0] });\n"
        "const enterPrevented = fireKey('Enter');\n"
        "const spacePrevented = fireKey(' ');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  rowHasOwnHandlers, picked, enterPrevented, spacePrevented,\n"
        "}));"
    )
    assert out["rowHasOwnHandlers"] is False
    assert out["picked"] == ["web:1", "web:1", "web:1"]
    assert out["enterPrevented"] is True
    assert out["spacePrevented"] is True


def test_all_static_es_modules_parse_as_esm() -> None:
    """Catch missing-brace rebase regressions in static/*.js before merge."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        return
    for js in sorted((REPO_ROOT / "src/nika/web/static").glob("*.js")):
        proc = subprocess.run(
            [node, "--input-type=module", "--check"],
            input=js.read_text(encoding="utf-8"),
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, f"{js.name}: {proc.stderr}"
