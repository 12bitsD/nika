"""Settings -> Skills modal contracts and exhaustive finite-state check.

Drives the bundled ``skill_settings.js`` / ``model_settings.js`` / ``app.js``
modules against a deterministic two-phase fake server (server commit -> client
delivery) and checks four invariants on every reachable BFS state:

- INV-1 (quiescent consistency): when no request is in flight, every rendered
  role checkbox matches the authoritative ``skills.toml`` enablement.
- INV-2 (focus stability): keyboard toggling never drops focus to ``BODY``.
- INV-3 (busy lockdown): while a toggle is in flight, role inputs are disabled;
  once settled, no input remains stuck disabled.
- INV-4 (tabs ARIA): ``tab[aria-controls]`` and ``tabpanel[aria-labelledby]``
  form a bidirectional pair with roving ``tabindex``.
"""

from __future__ import annotations

import re

from tests.support import REPO_ROOT, STATIC_URI, run_web_module

_HARNESS_PREAMBLE = f"""
import {{ SkillSettingsController }} from '{STATIC_URI}skill_settings.js';
import {{ bindSettingsTabs, switchSettingsTab }} from '{STATIC_URI}model_settings.js';

const bodyEl = fakeDoc.createElement('body');
fakeDoc.body = bodyEl;
fakeDoc.activeElement = bodyEl;
function detachTree(node) {{
  for (const c of [...(node.children || [])]) {{
    if (fakeDoc.activeElement === c) fakeDoc.activeElement = bodyEl;
    c.parentNode = null;
    detachTree(c);
  }}
}}
const _desc = Object.getOwnPropertyDescriptor(
  Object.getPrototypeOf(fakeDoc.createElement('div')), 'textContent'
);
const proto = Object.getPrototypeOf(fakeDoc.createElement('div'));
Object.defineProperty(proto, 'textContent', {{
  configurable: true,
  get() {{ return _desc.get.call(this); }},
  set(v) {{ detachTree(this); _desc.set.call(this, v); }},
}});
const _origReplace = proto.replaceChildren;
proto.replaceChildren = function (...nodes) {{
  detachTree(this);
  _origReplace.call(this, ...nodes);
}};
let _disabled = false;
Object.defineProperty(proto, 'disabled', {{
  configurable: true,
  get() {{ return _disabled; }},
  set(v) {{
    _disabled = Boolean(v);
    if (_disabled && fakeDoc.activeElement === this) {{
      fakeDoc.activeElement = bodyEl;
    }}
  }},
}});
for (const id of [
  'modelCfgOverlay', 'settingsTabModel', 'settingsTabSkills',
  'modelCfgBody', 'skillsCfgPanel', 'skillsCfgList', 'skillsCfgStatus',
  'skillsCfgRefreshBtn',
]) {{
  bodyEl.appendChild(fakeDoc.getElementById(id));
}}
fakeDoc.getElementById('modelCfgOverlay').classList.add('hidden');
fakeDoc.getElementById('modelCfgBody').setAttribute('role', 'tabpanel');
fakeDoc.getElementById('modelCfgBody').setAttribute('aria-labelledby', 'settingsTabModel');
fakeDoc.getElementById('skillsCfgPanel').setAttribute('role', 'tabpanel');
fakeDoc.getElementById('skillsCfgPanel').setAttribute('aria-labelledby', 'settingsTabSkills');
fakeDoc.getElementById('settingsTabModel').setAttribute('aria-controls', 'modelCfgBody');
fakeDoc.getElementById('settingsTabSkills').setAttribute('aria-controls', 'skillsCfgPanel');
switchSettingsTab(fakeDoc, 'model');
fakeDoc.querySelectorAll = (sel) => bodyEl.querySelectorAll(sel);
fakeDoc.querySelector = (sel) => bodyEl.querySelector(sel);
function roleInputs() {{
  const out = [];
  const walk = (n) => {{
    if (n.tagName === 'INPUT' && n.dataset?.role) out.push(n);
    for (const c of n.children || []) walk(c);
  }};
  walk(fakeDoc.getElementById('skillsCfgList'));
  return out;
}}
function findInput(name, role) {{
  return roleInputs().find(
    (n) => n.dataset.skill === name && n.dataset.role === role
  ) || null;
}}
function isConnected(n) {{
  let cur = n;
  while (cur) {{ if (cur === bodyEl) return true; cur = cur.parentNode; }}
  return false;
}}
function keydown(el, key) {{
  let prevented = false;
  const ev = {{
    key,
    target: el,
    preventDefault() {{ prevented = true; }},
  }};
  let cur = el;
  while (cur) {{
    const fn = cur.listeners?.keydown;
    if (fn) fn(ev);
    cur = cur.parentNode;
  }}
  return prevented;
}}
function makeServer(initial) {{
  const enabled = new Map(Object.entries(initial));
  const pending = [];
  const tick = () => new Promise((r) => setTimeout(r, 0));
  async function api(url, opt = {{}}) {{
    const method = opt.method || 'GET';
    const snapshot = () => ({{
      ok: true,
      roles: ['main', 'coder'],
      skills: [{{
        name: 'wiki', origin: 'builtin', status: 'ok', description: 'Wiki',
        enabled_roles: ['main', 'coder'].filter((r) => enabled.get(r)),
        missing_tools_by_role: {{}},
      }}],
    }});
    if (method === 'GET') {{
      const payload = snapshot();
      const body = JSON.stringify(payload);
      return await new Promise((resolve) => {{
        const entry = {{
          kind: 'load',
          deliver: () => {{
            const i = pending.indexOf(entry);
            if (i >= 0) pending.splice(i, 1);
            resolve({{ ok: true, status: 200, json: async () => JSON.parse(body) }});
          }},
        }};
        pending.push(entry);
      }});
    }}
    const req = JSON.parse(opt.body);
    const roles = req.role ? [req.role] : ['main', 'coder'];
    return await new Promise((resolve) => {{
      const entry = {{
        kind: 'toggle',
        roles,
        deliver: () => {{
          const i = pending.indexOf(entry);
          if (i >= 0) pending.splice(i, 1);
          for (const r of roles) {{
            if (req.enabled) enabled.set(r, req.name);
            else enabled.delete(r);
          }}
          const snapBody = JSON.stringify(snapshot());
          resolve({{ ok: true, status: 200, json: async () => JSON.parse(snapBody) }});
        }},
      }};
      pending.push(entry);
    }});
  }}
  return {{ enabled, pending, api, tick }};
}}
"""


def test_skill_settings_toggle_preserves_focus_and_updates_in_place() -> None:
    out = run_web_module(
        _HARNESS_PREAMBLE
        + """
const srv = makeServer({ main: 'wiki' });
const ctl = new SkillSettingsController(fakeDoc, {}, { api: srv.api });
const loadP = ctl.load();
srv.pending.shift().deliver();
await loadP;
const input = findInput('wiki', 'coder');
input.focus();
const beforeNode = input;
const toggleP = ctl.toggle('wiki', 'coder', true, input);
const disabledWhileBusy = findInput('wiki', 'coder').disabled;
await srv.tick();
srv.pending.shift().deliver();
await toggleP;
const afterNode = findInput('wiki', 'coder');
const quiescentEnabled = !roleInputs().some((n) => n.disabled);
const hasRedundantAriaLabel = roleInputs().some(
  (n) => n.getAttribute('aria-label') !== null
);
process.stdout.write(JSON.stringify({
  sameNode: beforeNode === afterNode,
  focusKept: fakeDoc.activeElement === afterNode && isConnected(afterNode),
  checked: afterNode.checked,
  serverEnabled: srv.enabled.get('coder') === 'wiki',
  disabledWhileBusy,
  quiescentEnabled,
  hasRedundantAriaLabel,
}));
"""
    )
    assert out["sameNode"] is True, out
    assert out["focusKept"] is True, out
    assert out["checked"] is True and out["serverEnabled"] is True, out
    assert out["disabledWhileBusy"] is True, out
    assert out["quiescentEnabled"] is True, out
    assert out["hasRedundantAriaLabel"] is False, out


def test_skill_settings_interleaved_load_and_toggles_converge() -> None:
    out = run_web_module(
        _HARNESS_PREAMBLE
        + """
const srv = makeServer({ main: 'wiki' });
const ctl = new SkillSettingsController(fakeDoc, {}, { api: srv.api });
const l0 = ctl.load();
srv.pending.shift().deliver();
await l0;

// Scenario A: GET snapshot is taken BEFORE the toggle commits, and the GET
// response is delivered first; the toggle commits afterwards.
const l1 = ctl.load();
const t1 = ctl.toggle('wiki', 'coder', true);
await srv.tick();
const firstLoad = srv.pending.find((p) => p.kind === 'load');
if (firstLoad) firstLoad.deliver();
srv.pending.find((p) => p.kind === 'toggle').deliver();
await t1;
const followupLoad = srv.pending.find((p) => p.kind === 'load');
if (followupLoad) followupLoad.deliver();
await l1;
const coderAfterLoadFirst = findInput('wiki', 'coder').checked;

// Scenario B: rapid toggles on two roles (then same cell twice); commits
// are serialized in click order and quiescent UI matches server.
const t2 = ctl.toggle('wiki', 'main', false);
const t3 = ctl.toggle('wiki', 'coder', false);
await srv.tick();
srv.pending.find((p) => p.kind === 'toggle').deliver();
await t2;
await srv.tick();
srv.pending.find((p) => p.kind === 'toggle').deliver();
await t3;
const t4 = ctl.toggle('wiki', 'main', true);
const t5 = ctl.toggle('wiki', 'main', false);
await srv.tick();
srv.pending.find((p) => p.kind === 'toggle').deliver();
await t4;
await srv.tick();
srv.pending.find((p) => p.kind === 'toggle').deliver();
await t5;
await new Promise((r) => setTimeout(r, 0));
const mainFinal = findInput('wiki', 'main').checked;
const coderFinal = findInput('wiki', 'coder').checked;
const anyDisabled = roleInputs().some((n) => n.disabled);
process.stdout.write(JSON.stringify({
  coderAfterLoadFirst,
  mainFinal,
  coderFinal,
  serverMain: srv.enabled.has('main'),
  serverCoder: srv.enabled.has('coder'),
  anyDisabled,
}));
"""
    )
    assert out["coderAfterLoadFirst"] is True, out
    assert out["mainFinal"] == out["serverMain"], out
    assert out["coderFinal"] == out["serverCoder"], out
    assert out["anyDisabled"] is False, out


def test_skill_settings_empty_roles_and_registry_error_not_duplicated() -> None:
    out = run_web_module(
        _HARNESS_PREAMBLE
        + """
const ctl = new SkillSettingsController(fakeDoc, {}, { api: async () => ({}) });
const list = fakeDoc.getElementById('skillsCfgList');
ctl.render({
  ok: true, roles: [], registry_error: '', scan_error: '',
  skills: [{name: 'wiki', origin: 'builtin', status: 'ok',
    description: 'd', enabled_roles: [], missing_tools_by_role: {}}],
});
let groups = 0;
const walk = (n) => {
  if (n.getAttribute?.('role') === 'group') groups++;
  for (const c of n.children || []) walk(c);
};
walk(list);
ctl.render({
  ok: true, roles: ['main'], registry_error: 'skills.toml parse error',
  scan_error: '', skills: [],
});
const errText = list.textContent;
process.stdout.write(JSON.stringify({
  groups,
  errChildren: list.children.length,
  hasRegistryError: errText.includes('skills.toml parse error'),
  emptyCount: errText.split('暂无技能').length - 1,
}));
"""
    )
    assert out["groups"] == 0, out
    assert out["hasRegistryError"] is True, out
    assert out["errChildren"] == 1, out
    assert out["emptyCount"] == 0, out


def test_settings_tabs_aria_keyboard_and_direct_skills_focus() -> None:
    html = (
        REPO_ROOT / "src/nika/web/static/index.html"
    ).read_text(encoding="utf-8")
    model_tab = re.search(r'<button[^>]*id="settingsTabModel"[^>]*>', html)
    skills_tab = re.search(r'<button[^>]*id="settingsTabSkills"[^>]*>', html)
    model_panel = re.search(r'<div[^>]*id="modelCfgBody"[^>]*>', html)
    skills_panel = re.search(r'<div[^>]*id="skillsCfgPanel"[^>]*>', html)
    assert model_tab and skills_tab and model_panel and skills_panel
    assert 'aria-controls="modelCfgBody"' in model_tab.group(0)
    assert 'aria-controls="skillsCfgPanel"' in skills_tab.group(0)
    assert 'tabindex="0"' in model_tab.group(0)
    assert 'tabindex="-1"' in skills_tab.group(0)
    assert 'role="tabpanel"' in model_panel.group(0)
    assert 'aria-labelledby="settingsTabModel"' in model_panel.group(0)
    assert 'role="tabpanel"' in skills_panel.group(0)
    assert 'aria-labelledby="settingsTabSkills"' in skills_panel.group(0)

    out = run_web_module(
        _HARNESS_PREAMBLE
        + f"""
import fs from 'node:fs';
const modelSrc = fs.readFileSync(new URL('model_settings.js', {str(STATIC_URI)!r}), 'utf8');
const appSrc = fs.readFileSync(new URL('app.js', {str(STATIC_URI)!r}), 'utf8');
const grab = (sig) => {{
  const s = appSrc.indexOf(sig); let d = 0, i = appSrc.indexOf('{{', s);
  for (; i < appSrc.length; i++) {{
    if (appSrc[i] === '{{') d++; else if (appSrc[i] === '}}' && --d === 0) return appSrc.slice(s, i + 1);
  }}
  throw new Error(sig);
}};
switchSettingsTab(fakeDoc, 'model');
const openedTabs = [];
bindSettingsTabs(fakeDoc, (t) => {{
  openedTabs.push(t);
  switchSettingsTab(fakeDoc, t);
}});
const modelTab = fakeDoc.getElementById('settingsTabModel');
const skillsTab = fakeDoc.getElementById('settingsTabSkills');
modelTab.focus();
const handledRight = keydown(modelTab, 'ArrowRight');
const afterRight = {{
  selected: skillsTab.getAttribute('aria-selected'),
  tabIndex: skillsTab.getAttribute('tabindex'),
  modelTabIndex: modelTab.getAttribute('tabindex'),
  focused: fakeDoc.activeElement?.id,
  panelHidden: fakeDoc.getElementById('skillsCfgPanel').classList.contains('hidden'),
}};
keydown(skillsTab, 'Home');
const afterHome = {{
  selected: modelTab.getAttribute('aria-selected'),
  focused: fakeDoc.activeElement?.id,
}};
keydown(modelTab, 'End');
const afterEnd = fakeDoc.activeElement?.id;
keydown(skillsTab, 'ArrowLeft');
const afterLeft = fakeDoc.activeElement?.id;

const AppCtor = new Function(
  'switchSettingsTab',
  'return class T {{' + grab('openSettingsTab(tab) {{') + '}}'
)(switchSettingsTab);
const app = new AppCtor();
app.doc = fakeDoc;
app.syncInert = () => {{}};
app.skillSettings = {{ load: async () => {{}} }};
app.modelSettings = {{
  els: {{ overlay: fakeDoc.getElementById('modelCfgOverlay') }},
  open: async () => {{}},
}};
fakeDoc.activeElement = bodyEl;
app.openSettingsTab('skills');
await new Promise((r) => setTimeout(r, 0));
const focusInsideModal = isConnected(fakeDoc.activeElement)
  && fakeDoc.activeElement !== bodyEl;
process.stdout.write(JSON.stringify({{
  moduleExportsTabBinding: /bindSettingsTabs|handleSettingsTabKey/.test(modelSrc),
  handledRight, afterRight, afterHome, afterEnd, afterLeft, focusInsideModal,
}}));
"""
    )
    assert out["handledRight"] is True, out
    assert out["afterRight"] == {
        "selected": "true",
        "tabIndex": "0",
        "modelTabIndex": "-1",
        "focused": "settingsTabSkills",
        "panelHidden": False,
    }, out
    assert out["afterHome"] == {
        "selected": "true",
        "focused": "settingsTabModel",
    }, out
    assert out["afterEnd"] == "settingsTabSkills", out
    assert out["afterLeft"] == "settingsTabModel", out
    assert out["focusInsideModal"] is True, out


def test_skill_settings_modal_bfs_invariants() -> None:
    out = run_web_module(
        _HARNESS_PREAMBLE
        + """
const queue = [{ server: { main: true, coder: false }, actions: [] }];
const seen = new Set();
let transitions = 0;
let quiescentSkillStates = 0;
let focusChecks = 0;
const violations = [];
const USER_ACTIONS = [
  'open_skills', 'space_main', 'space_coder', 'refresh', 'arrow_right', 'arrow_left',
];
while (queue.length) {
  const node = queue.shift();
  const key = JSON.stringify([node.server, node.actions]);
  if (seen.has(key)) continue;
  seen.add(key);

  fakeDoc.getElementById('skillsCfgList').textContent = '';
  fakeDoc.getElementById('skillsCfgStatus').textContent = '';
  switchSettingsTab(fakeDoc, 'model');
  bindSettingsTabs(fakeDoc, (t) => switchSettingsTab(fakeDoc, t));
  fakeDoc.activeElement = bodyEl;

  const srv = makeServer(
    Object.fromEntries(
      ['main', 'coder'].filter((r) => node.server[r]).map((r) => [r, 'wiki'])
    )
  );
  const ctl = new SkillSettingsController(fakeDoc, {}, { api: srv.api });
  let expectCheckboxFocus = false;
  let unsettled = 0;
  const track = (p) => {
    unsettled += 1;
    p.finally(() => { unsettled -= 1; });
  };
  const flush = async () => {
    for (let i = 0; i < 8; i++) await Promise.resolve();
  };

  const check = () => {
    if (violations.length >= 3) return;
    const quiescent = srv.pending.length === 0 && unsettled === 0;
    const skillsTabActive =
      fakeDoc.getElementById('settingsTabSkills').getAttribute('aria-selected') === 'true';
    const inputs = roleInputs();
    // INV-4: ARIA tabs wiring.
    for (const [tid, pid] of [
      ['settingsTabModel', 'modelCfgBody'],
      ['settingsTabSkills', 'skillsCfgPanel'],
    ]) {
      const t = fakeDoc.getElementById(tid);
      const p = fakeDoc.getElementById(pid);
      const sel = t.getAttribute('aria-selected') === 'true';
      if (
        t.getAttribute('aria-controls') !== pid ||
        p.getAttribute('role') !== 'tabpanel' ||
        p.getAttribute('aria-labelledby') !== tid ||
        t.getAttribute('tabindex') !== (sel ? '0' : '-1') ||
        p.classList.contains('hidden') === sel
      ) {
        violations.push({ inv: 'INV-4_ARIA', tid, actions: node.actions });
      }
    }
    if (skillsTabActive && inputs.length) {
      // INV-1: quiescent UI matches authoritative skills.toml.
      if (quiescent) {
        quiescentSkillStates++;
        if (expectCheckboxFocus) focusChecks++;
        for (const inp of inputs) {
          const want = srv.enabled.has(inp.dataset.role);
          if (inp.checked !== want) {
            violations.push({
              inv: 'INV-1_CONSISTENCY', role: inp.dataset.role,
              ui: inp.checked, want, actions: node.actions,
            });
          }
          if (inp.disabled) {
            violations.push({ inv: 'INV-3_STUCK_DISABLED', actions: node.actions });
          }
        }
        // INV-2: after a toggle, focus stays on a connected checkbox.
        if (
          expectCheckboxFocus &&
          (fakeDoc.activeElement === bodyEl ||
            fakeDoc.activeElement?.tagName !== 'INPUT' ||
            !isConnected(fakeDoc.activeElement))
        ) {
          violations.push({ inv: 'INV-2_FOCUS_LOST', actions: node.actions });
        }
      } else if (ctl._locked && !inputs.every((n) => n.disabled)) {
        violations.push({ inv: 'INV-3_UNLOCKED_WHILE_LOCKED', actions: node.actions });
      }
    }
  };

  const initialLoad = ctl.load();
  srv.pending.shift().deliver();
  await initialLoad;

  for (const act of node.actions) {
    if (act.startsWith('deliver:')) {
      const idx = Number(act.slice(8));
      const p = srv.pending[idx] || srv.pending[0];
      if (p) {
        p.deliver();
        await flush();
      }
    } else if (act === 'open_skills') {
      const btn = fakeDoc.getElementById('settingsTabSkills');
      btn.focus();
      switchSettingsTab(fakeDoc, 'skills');
      const lp = ctl.load();
      track(lp);
      if (srv.pending[0]) { srv.pending.shift().deliver(); await lp; }
    } else if (act === 'space_main' || act === 'space_coder') {
      const role = act === 'space_main' ? 'main' : 'coder';
      const inp = findInput('wiki', role);
      if (!inp) break;
      inp.focus();
      expectCheckboxFocus = true;
      track(ctl.toggle('wiki', role, !inp.checked, inp));
    } else if (act === 'refresh') {
      track(ctl.load());
    } else if (act === 'arrow_right' || act === 'arrow_left') {
      expectCheckboxFocus = false;
      const cur = fakeDoc.getElementById('settingsTabSkills').getAttribute('aria-selected') === 'true'
        ? fakeDoc.getElementById('settingsTabSkills')
        : fakeDoc.getElementById('settingsTabModel');
      cur.focus();
      keydown(cur, act === 'arrow_right' ? 'ArrowRight' : 'ArrowLeft');
    }
    await flush();
    check();
  }
  if (violations.length >= 3) break;

  if (node.actions.length >= 7) continue;
  const committed = {
    main: srv.enabled.has('main'),
    coder: srv.enabled.has('coder'),
  };
  for (const act of USER_ACTIONS) {
    if (
      (act.startsWith('space_') || act === 'refresh' || act.startsWith('arrow_')) &&
      !node.actions.includes('open_skills')
    ) continue;
    if (act === 'open_skills' && node.actions.includes('open_skills')) continue;
    transitions++;
    queue.push({ server: committed, actions: [...node.actions, act] });
  }
  for (let i = 0; i < Math.min(2, srv.pending.length); i++) {
    queue.push({ server: committed, actions: [...node.actions, `deliver:${i}`] });
  }
}
process.stdout.write(JSON.stringify({
  states: seen.size, transitions, quiescentSkillStates, focusChecks, violations,
}));
"""
    )
    assert out["violations"] == [], out
    assert out["states"] >= 50, out
    assert out["quiescentSkillStates"] >= 20, out
    assert out["focusChecks"] >= 10, out
