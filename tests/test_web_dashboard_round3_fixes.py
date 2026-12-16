"""PR #103 final round: Tab focus trap NodeList safety, IME Escape, view-switch focus."""

from __future__ import annotations

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_tab_focus_trap_handles_nodelist_without_array_methods() -> None:
    out = _run_node(
        f"""
        import {{ DashboardController }} from '{_STATIC}dashboard.js';
        (async () => {{
          const dash = new DashboardController(fakeDoc, {{ isMobile: () => false }});
          dash.opened = true;
          const mkBtn = (id) => {{
            const b = fakeDoc.createElement('button');
            b.id = id;
            b.disabled = false;
            b.tabIndex = 0;
            return b;
          }};
          const b1 = mkBtn('f1'), b2 = mkBtn('f2'), b3 = mkBtn('f3');
          const sheet = fakeDoc.getElementById('dashboardSheet');
          // Real DOM NodeList has no .filter / .includes.
          const nodeList = {{ 0: b1, 1: b2, 2: b3, length: 3 }};
          sheet.querySelectorAll = () => nodeList;

          fakeDoc.activeElement = b3;
          let errTab = '';
          try {{
            dash.handleKey({{ key: 'Tab', preventDefault() {{}}, stopPropagation() {{}} }});
          }} catch (e) {{ errTab = String(e); }}
          const afterTab = fakeDoc.activeElement?.id;

          fakeDoc.activeElement = b1;
          let errShift = '';
          try {{
            dash.handleKey({{ key: 'Tab', shiftKey: true, preventDefault() {{}}, stopPropagation() {{}} }});
          }} catch (e) {{ errShift = String(e); }}
          const afterShiftTab = fakeDoc.activeElement?.id;

          process.stdout.write(JSON.stringify({{ errTab, afterTab, errShift, afterShiftTab }}));
        }})();
        """
    )
    assert out == {
        "errTab": "",
        "afterTab": "f1",
        "errShift": "",
        "afterShiftTab": "f3",
    }, out


def test_escape_during_ime_composition_does_not_close_dashboard() -> None:
    out = _run_node(
        f"""
        import {{ DashboardController }} from '{_STATIC}dashboard.js';
        (async () => {{
          const dash = new DashboardController(fakeDoc, {{ isMobile: () => false }});
          dash.opened = true;
          dash.handleKey({{ key: 'Escape', isComposing: true, preventDefault() {{}}, stopPropagation() {{}} }});
          const openAfterComposing = dash.opened;
          dash.handleKey({{ key: 'Escape', keyCode: 229, preventDefault() {{}}, stopPropagation() {{}} }});
          const openAfter229 = dash.opened;
          dash.handleKey({{ key: 'Escape', isComposing: false, keyCode: 27, preventDefault() {{}}, stopPropagation() {{}} }});
          const openAfterNormalEsc = dash.opened;
          process.stdout.write(JSON.stringify({{ openAfterComposing, openAfter229, openAfterNormalEsc }}));
        }})();
        """
    )
    assert out == {
        "openAfterComposing": True,
        "openAfter229": True,
        "openAfterNormalEsc": False,
    }, out


def test_view_switch_buttons_keep_focus_after_rerender() -> None:
    out = _run_node(
        f"""
        import {{ DashboardController }} from '{_STATIC}dashboard.js';
        const walk = (el, pred, acc = []) => {{
          for (const c of el.children || []) {{
            if (c.tagName) {{ if (pred(c)) acc.push(c); walk(c, pred, acc); }}
          }}
          return acc;
        }};
        (async () => {{
          const proto = Object.getPrototypeOf(fakeDoc.createElement('div'));
          const origReplace = proto.replaceChildren;
          const detachTree = (node) => {{
            for (const c of [...(node.children || [])]) {{
              if (fakeDoc.activeElement === c) fakeDoc.activeElement = fakeDoc.body || null;
              c.parentNode = null;
              detachTree(c);
            }}
          }};
          proto.replaceChildren = function (...nodes) {{
            detachTree(this);
            origReplace.call(this, ...nodes);
          }};
          const dash = new DashboardController(fakeDoc, {{ isMobile: () => false }});
          dash.opened = true;
          dash.tab = 'watches';
          dash.data = {{ kpis: {{}}, specialists: [], tasks: [], usage: {{ daily: [] }}, memory: {{
            global_memory: 'a',
            domains: [{{ slug: 'dev', title: 'Dev', content: 'b' }}],
            commits: [{{ hash: 'abc1234', subject: 'init', date: '2026-12-16' }}],
          }} }};
          dash.watches = [{{ watch_id: 'w1', name: 'alpha', state: 'sleeping', schedule_id: null }}];
          const body = fakeDoc.getElementById('dashboardBody');
          dash.renderBody();
          const segBtn = dash.filterKindBtns.schedule;
          segBtn.focus();
          segBtn.onclick();
          const segFocus = fakeDoc.activeElement?.dataset?.focusKey || '';

          dash.tab = 'memory';
          dash.renderBody();
          const memBtns = walk(body, (n) => (n.dataset?.focusKey || '').startsWith('mem:domain:dev'));
          memBtns[0].focus();
          memBtns[0].onclick();
          const memFocus = fakeDoc.activeElement?.dataset?.focusKey || '';
          process.stdout.write(JSON.stringify({{ segFocus, memFocus }}));
        }})();
        """
    )
    assert out == {
        "segFocus": "watch-filter-kind:schedule",
        "memFocus": "mem:domain:dev",
    }, out
