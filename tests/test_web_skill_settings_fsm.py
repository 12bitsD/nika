"""Settings -> Skills modal contracts and exhaustive finite-state check.

Drives the bundled ``skill_settings.js`` / ``model_settings.js`` / ``app.js``
modules against a deterministic two-phase fake server (commit -> deliver, with
success and failure branches) and checks four invariants on every deduplicated
reachable BFS state:

- INV-1 (quiescent consistency): when no request is in flight, every rendered
  role checkbox matches the authoritative ``skills.toml`` enablement.
- INV-2 (focus stability): keyboard toggling never drops focus to ``BODY`` or
  steals focus back after the user moved elsewhere.
- INV-3 (busy lockdown): a cell with an in-flight toggle is disabled; once
  settled (and unlocked), no checkbox remains stuck disabled, even on failure.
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
Object.defineProperty(proto, 'disabled', {{
  configurable: true,
  get() {{ return Boolean(this._disabled); }},
  set(v) {{
    this._disabled = Boolean(v);
    if (this._disabled && fakeDoc.activeElement === this) {{
      fakeDoc.activeElement = bodyEl;
    }}
  }},
}});
const _origFocus = proto.focus;
proto.focus = function () {{
  if (this.disabled) return;
  _origFocus.call(this);
  this.onfocus?.({{ target: this }});
  this.dispatch?.('focusin');
}};
proto.dispatch = function (type) {{
  let cur = this;
  while (cur) {{
    const fn = cur.listeners?.[type];
    if (fn) fn({{ target: this }});
    cur = cur.parentNode;
  }}
}};
for (const id of [
  'modelCfgOverlay', 'settingsTabModel', 'settingsTabSkills',
  'modelCfgBody', 'skillsCfgPanel', 'skillsCfgList', 'skillsCfgStatus',
  'skillsCfgRefreshBtn', 'modelCfgId',
]) {{
  bodyEl.appendChild(fakeDoc.getElementById(id));
}}
fakeDoc.getElementById('modelCfgOverlay').appendChild(
  fakeDoc.getElementById('skillsCfgPanel')
);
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
function openModal() {{
  fakeDoc.getElementById('modelCfgOverlay').classList.remove('hidden');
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
      const body = JSON.stringify(snapshot());
      const bodyRoles = ['main', 'coder'].filter((r) => enabled.get(r));
      return await new Promise((resolve) => {{
        const entry = {{
          kind: 'load',
          bodyRoles,
          deliver: (ok = true) => {{
            const i = pending.indexOf(entry);
            if (i >= 0) pending.splice(i, 1);
            resolve({{ ok, status: ok ? 200 : 503, json: async () => ok ? JSON.parse(body) : ({{ ok: false, error: 'offline' }}) }});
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
        deliver: (ok = true) => {{
          const i = pending.indexOf(entry);
          if (i >= 0) pending.splice(i, 1);
          if (!ok) {{
            resolve({{ ok: false, status: 503, json: async () => ({{ ok: false, error: 'write failed' }}) }});
            return;
          }}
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


def test_switching_back_to_model_tab_does_not_reopen_or_steal_focus() -> None:
    out = run_web_module(
        _HARNESS_PREAMBLE
        + f"""
import fs from 'node:fs';
const appSrc = fs.readFileSync(new URL('app.js', {str(STATIC_URI)!r}), 'utf8');
const grab = (sig) => {{
  const s = appSrc.indexOf(sig); let d = 0, i = appSrc.indexOf('{{', s);
  for (; i < appSrc.length; i++) {{
    if (appSrc[i] === '{{') d++; else if (appSrc[i] === '}}' && --d === 0) return appSrc.slice(s, i + 1);
  }}
  throw new Error(sig);
}};
const AppCtor = new Function(
  'switchSettingsTab',
  'return class T {{' + grab('openSettingsTab(tab) {{') + '}}'
)(switchSettingsTab);
const app = new AppCtor();
app.doc = fakeDoc;
app.syncInert = () => {{}};
let openCalls = 0;
app.skillSettings = {{ load: async () => {{}} }};
app.modelSettings = {{
  els: {{ overlay: fakeDoc.getElementById('modelCfgOverlay') }},
  open: async () => {{ openCalls += 1; fakeDoc.getElementById('modelCfgId').focus(); }},
}};
fakeDoc.getElementById('modelCfgId').value = 'unsaved-edit';
bindSettingsTabs(fakeDoc, (t) => app.openSettingsTab(t));
app.openSettingsTab('skills');
const skillsTab = fakeDoc.getElementById('settingsTabSkills');
skillsTab.focus();
keydown(skillsTab, 'ArrowLeft');
await new Promise((r) => setTimeout(r, 0));
const modelTab = fakeDoc.getElementById('settingsTabModel');
const focusedAfterLeft = fakeDoc.activeElement?.id;
keydown(modelTab, 'ArrowRight');
await new Promise((r) => setTimeout(r, 0));
const focusedAfterRight = fakeDoc.activeElement?.id;
process.stdout.write(JSON.stringify({{
  openCalls,
  focusedAfterLeft,
  focusedAfterRight,
  formValue: fakeDoc.getElementById('modelCfgId').value,
}}));
"""
    )
    assert out["openCalls"] == 0, out
    assert out["focusedAfterLeft"] == "settingsTabModel", out
    assert out["focusedAfterRight"] == "settingsTabSkills", out
    assert out["formValue"] == "unsaved-edit", out


def test_toggle_failure_unlocks_checkbox_even_when_reload_fails() -> None:
    out = run_web_module(
        _HARNESS_PREAMBLE
        + """
const srv = makeServer({ main: 'wiki' });
let getCount = 0;
const realApi = srv.api;
const ctl = new SkillSettingsController(fakeDoc, {}, {
  api: (url, opt) => {
    if (!opt || !opt.method) {
      getCount += 1;
      if (getCount > 1) return Promise.resolve({ ok: false, status: 503, json: async () => ({ ok: false, error: 'offline' }) });
    }
    return realApi(url, opt);
  },
});
openModal();
const l0 = ctl.load();
srv.pending.shift().deliver();
await l0;
const input = findInput('wiki', 'coder');
const beforeChecked = input.checked;
input.focus();
const p = ctl.toggle('wiki', 'coder', true, input);
await srv.tick();
srv.pending.find((x) => x.kind === 'toggle').deliver(false);
await p;
await srv.tick();
const after = findInput('wiki', 'coder');
process.stdout.write(JSON.stringify({
  beforeChecked,
  checked: after.checked,
  disabled: after.disabled,
  serverCoder: srv.enabled.has('coder'),
  isErr: fakeDoc.getElementById('skillsCfgStatus').classList.contains('err-text'),
}));
"""
    )
    assert out["disabled"] is False, out
    assert out["checked"] == out["beforeChecked"], out
    assert out["serverCoder"] is False, out
    assert out["isErr"] is True, out


def test_stale_toggle_response_does_not_steal_focus_after_user_moves() -> None:
    out = run_web_module(
        _HARNESS_PREAMBLE
        + """
const srv = makeServer({ main: 'wiki' });
const ctl = new SkillSettingsController(fakeDoc, {}, { api: srv.api });
openModal();
const l0 = ctl.load();
srv.pending.shift().deliver();
await l0;

// Case 1: toggle A, then move focus to B and toggle B; A resolves first.
const a = findInput('wiki', 'main');
const b = findInput('wiki', 'coder');
a.focus();
const tA = ctl.toggle('wiki', 'main', false, a);
b.focus();
const tB = ctl.toggle('wiki', 'coder', true, b);
await srv.tick();
srv.pending.find((x) => x.kind === 'toggle').deliver();
await tA;
const focusAfterA = fakeDoc.activeElement?.dataset?.role || fakeDoc.activeElement?.tagName;
await srv.tick();
srv.pending.find((x) => x.kind === 'toggle').deliver();
await tB;
const focusAfterB = fakeDoc.activeElement?.dataset?.role || fakeDoc.activeElement?.tagName;

// Case 2: toggle A, then user clicks blank modal area; A resolves later.
a.focus();
const tA2 = ctl.toggle('wiki', 'main', true, a);
const panel = fakeDoc.getElementById('skillsCfgPanel');
panel.dispatch('mousedown');
panel.dispatch('click');
fakeDoc.activeElement = bodyEl;
await srv.tick();
srv.pending.find((x) => x.kind === 'toggle').deliver();
await tA2;
const focusAfterBlankClick = fakeDoc.activeElement === bodyEl
  ? 'BODY'
  : (fakeDoc.activeElement?.dataset?.role || fakeDoc.activeElement?.tagName);
process.stdout.write(JSON.stringify({ focusAfterA, focusAfterB, focusAfterBlankClick }));
"""
    )
    assert out["focusAfterA"] != "main", out
    assert out["focusAfterB"] == "coder", out
    assert out["focusAfterBlankClick"] != "main", out


def test_render_keeps_in_flight_cells_disabled() -> None:
    out = run_web_module(
        _HARNESS_PREAMBLE
        + """
const srv = makeServer({ main: 'wiki' });
const ctl = new SkillSettingsController(fakeDoc, {}, { api: srv.api });
openModal();
const l0 = ctl.load();
srv.pending.shift().deliver();
await l0;
const p = ctl.toggle('wiki', 'coder', true);
await srv.tick();
// A concurrent load returns an older snapshot while coder toggle is in flight.
const l1 = ctl.load();
srv.pending.find((x) => x.kind === 'load').deliver();
await l1;
const coderDuringToggle = findInput('wiki', 'coder').disabled;
const mainDuringToggle = findInput('wiki', 'main').disabled;
srv.pending.find((x) => x.kind === 'toggle').deliver();
await p;
await srv.tick();
process.stdout.write(JSON.stringify({
  coderDuringToggle, mainDuringToggle,
  coderChecked: findInput('wiki', 'coder').checked,
  coderDisabledAfter: findInput('wiki', 'coder').disabled,
}));
"""
    )
    assert out["coderDuringToggle"] is True, out
    assert out["mainDuringToggle"] is False, out
    assert out["coderChecked"] is True, out
    assert out["coderDisabledAfter"] is False, out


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
        + """
switchSettingsTab(fakeDoc, 'model');
bindSettingsTabs(fakeDoc, (t) => switchSettingsTab(fakeDoc, t));
const modelTab = fakeDoc.getElementById('settingsTabModel');
const skillsTab = fakeDoc.getElementById('settingsTabSkills');
modelTab.focus();
const handledRight = keydown(modelTab, 'ArrowRight');
const afterRight = {
  selected: skillsTab.getAttribute('aria-selected'),
  tabIndex: skillsTab.getAttribute('tabindex'),
  modelTabIndex: modelTab.getAttribute('tabindex'),
  focused: fakeDoc.activeElement?.id,
  panelHidden: fakeDoc.getElementById('skillsCfgPanel').classList.contains('hidden'),
};
keydown(skillsTab, 'Home');
const afterHome = {
  selected: modelTab.getAttribute('aria-selected'),
  focused: fakeDoc.activeElement?.id,
};
keydown(modelTab, 'End');
const afterEnd = fakeDoc.activeElement?.id;
keydown(skillsTab, 'ArrowLeft');
const afterLeft = fakeDoc.activeElement?.id;
process.stdout.write(JSON.stringify({ handledRight, afterRight, afterHome, afterEnd, afterLeft }));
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
    assert out["afterEnd"] == "settingsTabPlugins", out
    assert out["afterLeft"] == "settingsTabModel", out


def test_skill_settings_modal_bfs_invariants() -> None:
    out = run_web_module(
        _HARNESS_PREAMBLE
        + """
const INIT = { main: 'wiki' };
const queue = [[]];
const seen = new Set();
let transitions = 0;
let quiescentChecks = 0;
let busyChecks = 0;
let focusChecks = 0;
let hitStateCap = false;
const violations = [];
const USER_ACTIONS = [
  'space_main', 'space_coder', 'refresh', 'arrow_right', 'arrow_left', 'click_blank',
];
const flush = async () => { for (let i = 0; i < 10; i++) await Promise.resolve(); };

while (queue.length) {
  const actions = queue.shift();
  // Deterministic replay from one fixed initial state.
  fakeDoc.getElementById('skillsCfgList').textContent = '';
  fakeDoc.getElementById('skillsCfgStatus').textContent = '';
  switchSettingsTab(fakeDoc, 'skills');
  bindSettingsTabs(fakeDoc, (t) => switchSettingsTab(fakeDoc, t));
  openModal();
  fakeDoc.activeElement = bodyEl;

  const srv = makeServer(INIT);
  const ctl = new SkillSettingsController(fakeDoc, {}, { api: srv.api });
  // Independent test-stub oracle for in-flight toggles (does not read _busySeq).
  const activeToggles = [];
  const origToggle = ctl.toggle.bind(ctl);
  ctl.toggle = (name, role, enabled, input) => {
    for (const prev of activeToggles) {
      if (!prev.done && prev.name === name && prev.role === role) prev.latest = false;
    }
    const rec = { name, role, enabled, done: false, latest: true };
    activeToggles.push(rec);
    const p = origToggle(name, role, enabled, input);
    p.then(() => { rec.done = true; }, () => { rec.done = true; });
    return p;
  };
  let expectCheckboxFocus = false;
  let unsettled = 0;
  const track = (p) => {
    unsettled += 1;
    p.then(() => { unsettled -= 1; }, () => { unsettled -= 1; });
  };
  const initialLoad = ctl.load();
  srv.pending.shift().deliver();
  await initialLoad;
  fakeDoc.getElementById('settingsTabSkills').focus();

  const check = () => {
    if (violations.length >= 4) return;
    const quiescent = srv.pending.length === 0 && unsettled === 0;
    const skillsTabActive =
      fakeDoc.getElementById('settingsTabSkills').getAttribute('aria-selected') === 'true';
    const inputs = roleInputs();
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
        violations.push({ inv: 'INV-4_ARIA', tid, trace: actions });
      }
    }
    if (!skillsTabActive || !inputs.length) return;
    if (quiescent) {
      quiescentChecks++;
      for (const inp of inputs) {
        const want = srv.enabled.has(inp.dataset.role);
        if (inp.checked !== want) {
          violations.push({
            inv: 'INV-1_CONSISTENCY', role: inp.dataset.role,
            ui: inp.checked, want, trace: actions,
          });
        }
        if (inp.disabled && !ctl._locked) {
          violations.push({ inv: 'INV-3_STUCK_DISABLED', role: inp.dataset.role, trace: actions });
        }
      }
      if (expectCheckboxFocus) {
        focusChecks++;
        if (
          fakeDoc.activeElement === bodyEl ||
          fakeDoc.activeElement?.tagName !== 'INPUT' ||
          !isConnected(fakeDoc.activeElement)
        ) {
          violations.push({ inv: 'INV-2_FOCUS_LOST', trace: actions });
        }
      }
    } else {
      busyChecks++;
      for (const t of activeToggles) {
        if (t.done) continue;
        const inp = findInput(t.name, t.role);
        if (inp && !inp.disabled) {
          violations.push({ inv: 'INV-3_BUSY_CELL_ENABLED', role: t.role, trace: actions });
        }
      }
    }
  };
  check();

  for (const act of actions) {
    if (act.startsWith('deliver_ok:') || act.startsWith('deliver_fail:')) {
      const [kind, idxStr] = act.split(':');
      const p = srv.pending[Number(idxStr)] || srv.pending[0];
      if (p) {
        p.deliver(kind === 'deliver_ok');
        await flush();
      }
    } else if (act === 'space_main' || act === 'space_coder') {
      const role = act === 'space_main' ? 'main' : 'coder';
      const inp = findInput('wiki', role);
      if (!inp) break;
      inp.focus();
      expectCheckboxFocus = true;
      track(ctl.toggle('wiki', role, !inp.checked, inp));
    } else if (act === 'refresh') {
      track(ctl.load());
    } else if (act === 'click_blank') {
      expectCheckboxFocus = false;
      fakeDoc.getElementById('skillsCfgPanel').dispatch('mousedown');
      fakeDoc.activeElement = bodyEl;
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
  if (violations.length >= 4) break;

  const act = fakeDoc.activeElement;
  const focusId = !act || act === bodyEl
    ? 'BODY'
    : act.id || (act.dataset?.role ? `cb:${act.dataset.role}` : act.tagName);
  const stateKey = JSON.stringify({
    tab: fakeDoc.getElementById('settingsTabSkills').getAttribute('aria-selected'),
    dom: roleInputs().map((n) => [n.dataset.role, n.checked, n.disabled]),
    focus: focusId,
    focusCell: ctl._focusCell ? ctl._focusCell.skill + ':' + ctl._focusCell.role : null,
    server: [srv.enabled.has('main'), srv.enabled.has('coder')],
    pending: srv.pending.map(
      (p) => p.kind + ':' + (p.roles || p.bodyRoles || []).join(',')
    ),
    toggles: activeToggles
      .filter((t) => !t.done)
      .map((t) => [t.role, t.enabled, t.latest]),
    epochsSynced: ctl._appliedToggleEpoch === ctl._toggleEpoch,
    unsettled,
  });
  if (seen.has(stateKey)) continue;
  seen.add(stateKey);
  if (seen.size > 40000) { hitStateCap = true; break; }
  if (actions.length >= 8) continue;

  for (const actName of USER_ACTIONS) {
    transitions++;
    queue.push([...actions, actName]);
  }
  for (let i = 0; i < srv.pending.length; i++) {
    transitions += 2;
    queue.push([...actions, `deliver_ok:${i}`]);
    queue.push([...actions, `deliver_fail:${i}`]);
  }
}
process.stdout.write(JSON.stringify({
  states: seen.size, transitions, quiescentChecks, busyChecks, focusChecks,
  hitStateCap, violations,
}));
"""
    )
    assert out["violations"] == [], out
    assert out["hitStateCap"] is False, out
    assert out["states"] >= 40, out
    assert out["transitions"] > out["states"], out
    assert out["quiescentChecks"] >= 20, out
    assert out["busyChecks"] >= 10, out
    assert out["focusChecks"] >= 10, out


def test_load_rechecks_freshness_after_json_body_read() -> None:
    out = run_web_module(
        _HARNESS_PREAMBLE
        + """
const srv = makeServer({ main: 'wiki' });
let loadBodyGate = null;
let toggleBodyGate = null;
const realApi = srv.api;
const ctl = new SkillSettingsController(fakeDoc, {}, {
  api: async (url, opt) => {
    const r = await realApi(url, opt);
    if (!opt || !opt.method) {
      if (srv.pending.length === 0 && loadBodyGate === null && ctl._toggleEpoch === 1) {
        return {
          ok: r.ok, status: r.status,
          json: () => new Promise((resolve) => {
            loadBodyGate = async () => resolve(await r.json());
          }),
        };
      }
      return r;
    }
    return {
      ok: r.ok, status: r.status,
      json: () => new Promise((resolve) => {
        toggleBodyGate = async () => resolve(await r.json());
      }),
    };
  },
});
openModal();
const l0 = ctl.load();
srv.pending.shift().deliver();
await l0;

// 1. Refresh GET captures old snapshot (coder=false, main=true).
const lRefresh = ctl.load();
await srv.tick();
// 2. User toggles coder ON; POST commits and resolves headers, body held.
const t1 = ctl.toggle('wiki', 'coder', true);
await srv.tick();
srv.pending.find((x) => x.kind === 'toggle').deliver(true);
for (let i = 0; i < 6; i++) await Promise.resolve();
// 3. Refresh headers arrive; load() passes epoch check and awaits r.json().
srv.pending.find((x) => x.kind === 'load').deliver(true);
for (let i = 0; i < 8; i++) await Promise.resolve();
// 4. Toggle body resolves first and renders new state.
toggleBodyGate();
await t1;
// 5. Stale refresh body resolves afterwards.
loadBodyGate();
for (let i = 0; i < 10; i++) await Promise.resolve();
for (const p of [...srv.pending]) p.deliver(true);
await lRefresh;
await srv.tick();
for (const p of [...srv.pending]) p.deliver(true);
await srv.tick();
process.stdout.write(JSON.stringify({
  coderChecked: findInput('wiki', 'coder').checked,
  mainChecked: findInput('wiki', 'main').checked,
  serverCoder: srv.enabled.has('coder'),
  serverMain: srv.enabled.has('main'),
}));
"""
    )
    assert out["serverCoder"] is True and out["serverMain"] is True, out
    assert out["coderChecked"] is True, out
    assert out["mainChecked"] is True, out


def test_busy_cell_stays_disabled_until_toggle_body_applied() -> None:
    out = run_web_module(
        _HARNESS_PREAMBLE
        + """
const srv = makeServer({ main: 'wiki' });
let toggleBodyGate = null;
const realApi = srv.api;
const ctl = new SkillSettingsController(fakeDoc, {}, {
  api: async (url, opt) => {
    const r = await realApi(url, opt);
    if (opt && opt.method) {
      return {
        ok: r.ok, status: r.status,
        json: () => new Promise((resolve) => {
          toggleBodyGate = async () => resolve(await r.json());
        }),
      };
    }
    return r;
  },
});
openModal();
const l0 = ctl.load();
srv.pending.shift().deliver();
await l0;
const p = ctl.toggle('wiki', 'coder', true);
await srv.tick();
srv.pending.find((x) => x.kind === 'toggle').deliver(true);
for (let i = 0; i < 8; i++) await Promise.resolve();
// Headers arrived, but body not yet parsed/applied: cell must remain disabled.
const disabledBeforeBody = findInput('wiki', 'coder').disabled;
const l1 = ctl.load();
srv.pending.find((x) => x.kind === 'load').deliver(true);
await l1;
const disabledAfterConcurrentRender = findInput('wiki', 'coder').disabled;
toggleBodyGate();
await p;
process.stdout.write(JSON.stringify({
  disabledBeforeBody,
  disabledAfterConcurrentRender,
  disabledAfterDone: findInput('wiki', 'coder').disabled,
}));
"""
    )
    assert out["disabledBeforeBody"] is True, out
    assert out["disabledAfterConcurrentRender"] is True, out
    assert out["disabledAfterDone"] is False, out


def test_superseded_toggle_updates_epoch_and_failure_rolls_back_to_confirmed() -> None:
    out = run_web_module(
        _HARNESS_PREAMBLE
        + """
const srv = makeServer({ main: 'wiki' });
let failGets = false;
const realApi = srv.api;
const ctl = new SkillSettingsController(fakeDoc, {}, {
  api: (url, opt) => {
    if ((!opt || !opt.method) && failGets) {
      return Promise.resolve({ ok: false, status: 503, json: async () => ({ ok: false, error: 'offline' }) });
    }
    return realApi(url, opt);
  },
});
openModal();
const l0 = ctl.load();
srv.pending.shift().deliver();
await l0;
// Concurrent stale load re-renders coder=false while first toggle is busy.
const t1 = ctl.toggle('wiki', 'coder', true);
await srv.tick();
const lStale = ctl.load();
srv.pending.find((x) => x.kind === 'load').deliver(true);
await lStale;
// Second toggle on same cell supersedes #1.
const t2 = ctl.toggle('wiki', 'coder', true);
await srv.tick();
srv.pending.find((x) => x.kind === 'toggle').deliver(true);
await t1;
const epochAfterFirst = ctl._appliedToggleEpoch;
await srv.tick();
failGets = true;
srv.pending.find((x) => x.kind === 'toggle').deliver(false);
await t2;
await srv.tick();
process.stdout.write(JSON.stringify({
  epochAfterFirst,
  toggleEpoch: ctl._toggleEpoch,
  checked: findInput('wiki', 'coder').checked,
  serverCoder: srv.enabled.has('coder'),
}));
"""
    )
    assert out["toggleEpoch"] == 2, out
    assert out["epochAfterFirst"] >= 1, out
    assert out["serverCoder"] is True, out
    assert out["checked"] is True, out


def test_click_modal_title_or_tab_bar_blank_clears_pending_focus() -> None:
    out = run_web_module(
        _HARNESS_PREAMBLE
        + """
const card = fakeDoc.createElement('div');
card.className = 'model-cfg-card';
const title = fakeDoc.createElement('div');
title.className = 'model-cfg-title';
title.textContent = '设置';
const overlay = fakeDoc.getElementById('modelCfgOverlay');
overlay.insertBefore ? overlay.insertBefore(title, overlay.children[0]) : overlay.appendChild(title);
const srv = makeServer({ main: 'wiki' });
const ctl = new SkillSettingsController(fakeDoc, {}, { api: srv.api });
openModal();
const l0 = ctl.load();
srv.pending.shift().deliver();
await l0;
const a = findInput('wiki', 'main');
a.focus();
const t = ctl.toggle('wiki', 'main', false, a);
title.dispatch('mousedown');
fakeDoc.activeElement = bodyEl;
await srv.tick();
srv.pending.find((x) => x.kind === 'toggle').deliver();
await t;
const focusAfterTitle = fakeDoc.activeElement === bodyEl
  ? 'BODY' : (fakeDoc.activeElement?.dataset?.role || fakeDoc.activeElement?.tagName);
process.stdout.write(JSON.stringify({ focusAfterTitle }));
"""
    )
    assert out["focusAfterTitle"] == "BODY", out


def test_cross_cell_toggle_body_order_cannot_clobber_newer_snapshot() -> None:
    out = run_web_module(
        _HARNESS_PREAMBLE
        + """
const srv = makeServer({ main: 'wiki' });
let t1BodyGate = null;
let toggleCalls = 0;
const realApi = srv.api;
const ctl = new SkillSettingsController(fakeDoc, {}, {
  api: async (url, opt) => {
    const r = await realApi(url, opt);
    if (opt && opt.method) {
      toggleCalls += 1;
      if (toggleCalls === 1) {
        return {
          ok: r.ok, status: r.status,
          json: () => new Promise((resolve) => {
            t1BodyGate = async () => resolve(await r.json());
          }),
        };
      }
    }
    return r;
  },
});
openModal();
const l0 = ctl.load();
srv.pending.shift().deliver();
await l0;

const t1 = ctl.toggle('wiki', 'main', false);
await srv.tick();
srv.pending.find((x) => x.kind === 'toggle').deliver(true);
for (let i = 0; i < 8; i++) await Promise.resolve();

// Start second toggle on coder while toggle1's body is still unread.
let t2Settled = false;
const t2 = ctl.toggle('wiki', 'coder', true).then(() => { t2Settled = true; });
await srv.tick();
const pendingToggle2 = srv.pending.find((x) => x.kind === 'toggle');
if (pendingToggle2) pendingToggle2.deliver(true);
for (let i = 0; i < 10; i++) await Promise.resolve();
// Release toggle1's body after toggle2 had a chance to finish first.
if (t1BodyGate) t1BodyGate();
await t1;
await srv.tick();
for (const p of [...srv.pending]) if (p.kind === 'toggle') p.deliver(true);
await t2;
await srv.tick();
process.stdout.write(JSON.stringify({
  t2SettledBeforeT1Body: t2Settled,
  mainChecked: findInput('wiki', 'main').checked,
  coderChecked: findInput('wiki', 'coder').checked,
  confirmedRoles: (ctl._confirmedSkills.get('wiki')?.enabled_roles || []).slice().sort(),
  serverMain: srv.enabled.has('main'),
  serverCoder: srv.enabled.has('coder'),
}));
"""
    )
    assert out["serverMain"] is False and out["serverCoder"] is True, out
    assert out["mainChecked"] is False, out
    assert out["coderChecked"] is True, out
    assert out["confirmedRoles"] == ["coder"], out
