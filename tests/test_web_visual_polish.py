"""Dual-theme reduction and HCI-driven typography, color, and layout contracts."""

from __future__ import annotations

import re

from tests.support import REPO_ROOT
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node

REMOVED_THEMES = ("phosphor", "midnight", "oxocarbon")


def test_only_amber_and_paper_themes_remain() -> None:
    css = (REPO_ROOT / "src/nika/web/static/styles.css").read_text(
        encoding="utf-8"
    )
    for removed in REMOVED_THEMES:
        assert f'data-theme="{removed}"' not in css
    out = _run_node(
        f"import {{ THEMES }} from '{_STATIC}store.js';\n"
        "process.stdout.write(JSON.stringify(THEMES.map((t) => t.id)));"
    )
    assert out == ["amber", "paper"]


def test_removed_saved_theme_falls_back_to_amber() -> None:
    out = _run_node(
        f"import {{ applyThemeName }} from '{_STATIC}store.js';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  removed: applyThemeName('midnight'),\n"
        "  paper: applyThemeName('paper'),\n"
        "  empty: applyThemeName(''),\n"
        "}));"
    )
    assert out == {"removed": "amber", "paper": "paper", "empty": "amber"}


def test_theme_switch_renders_labeled_two_state_segments() -> None:
    out = _run_node(
        f"import {{ renderThemeControls, syncThemeControls }} from '{_STATIC}sidebar.js';\n"
        "const picked = [];\n"
        "renderThemeControls(fakeDoc, (id) => picked.push(id));\n"
        "syncThemeControls(fakeDoc, 'paper');\n"
        "const box = fakeDoc.getElementById('themeDots');\n"
        "const segs = box.querySelectorAll('.theme-seg');\n"
        "fakeDoc.querySelectorAll = (sel) => sel === '.theme-seg' ? segs : [];\n"
        "syncThemeControls(fakeDoc, 'paper');\n"
        "segs[1].onclick();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  count: segs.length,\n"
        "  labels: segs.map((s) => s.textContent),\n"
        "  pressed: segs.map((s) => s.getAttribute('aria-pressed')),\n"
        "  picked,\n"
        "}));"
    )
    assert out["count"] == 2
    assert any("深色" in label for label in out["labels"])
    assert any("浅色" in label for label in out["labels"])
    assert out["pressed"] == ["false", "true"]
    assert out["picked"] == ["paper"]


def test_typography_and_layout_hci_tokens() -> None:
    css = (REPO_ROOT / "src/nika/web/static/styles.css").read_text(
        encoding="utf-8"
    )
    root = css.split("/* Buttons & controls */")[0]
    assert "--text-prose: 15px;" in root
    assert "--leading-prose: 1.82;" in root
    assert "--tracking-cjk: 0.01em;" in root
    assert "--turn-gap: 32px;" in root
    assert "--measure-prose: 68ch;" in root
    assert re.search(r"\.theme-seg\s*\{", css)
    assert ".theme-dots" in css


def test_hci_audit_matrix_has_1000_grounded_items() -> None:
    doc = (REPO_ROOT / "docs/design/ui-hci-1000-audit.md").read_text(
        encoding="utf-8"
    )
    css = (REPO_ROOT / "src/nika/web/static/styles.css").read_text(
        encoding="utf-8"
    )
    rows = [
        line
        for line in doc.splitlines()
        if line.startswith("| HCI-")
    ]
    assert len(rows) == 1000
    seen_points: set[str] = set()
    for idx, line in enumerate(rows, start=1):
        cells = [c.strip() for c in line.strip("|").split("|")]
        assert len(cells) == 8
        hid, _surface, sel, _dim, _aspect, point, reason, status = cells
        assert hid == f"HCI-{idx:04d}"
        selector = sel.strip("`")
        assert selector in css, f"missing selector {selector} in styles.css"
        assert len(point) >= 20 and point not in seen_points
        seen_points.add(point)
        assert "：" in reason and len(reason) >= 20
        assert status in ("已落地", "持续优化")
