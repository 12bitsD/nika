from __future__ import annotations

from tests.support import STATIC_URI, run_web_module


def test_plugin_market_settings_flow() -> None:
    out = run_web_module(
        f"import {{ PluginSettingsController }} from '{STATIC_URI}plugin_settings.js';\n"
        f"import {{ switchSettingsTab }} from '{STATIC_URI}model_settings.js';\n"
        "const calls = [];\n"
        "const api = async (url, options = {}) => {\n"
        "  calls.push({ url, options });\n"
        "  let data = { ok: true };\n"
        "  if (url === '/api/plugins/sources') data = { ok: true, sources: ['file:///market.json'] };\n"
        "  if (url.startsWith('/api/plugins/market')) data = { ok: true, title: 'Market', plugins: [{ name: 'demo', title: 'Demo', version: '1.0.0', description: 'demo plugin' }] };\n"
        "  if (url === '/api/plugins/inspect') data = { ok: true, plan_id: 'plan-1', kind: 'mcp_stdio', summary: 'compatible', warnings: [] };\n"
        "  if (url === '/api/plugins/install') data = { ok: true, destination: '/home/.nika/config.toml' };\n"
        "  return { ok: true, status: 200, json: async () => data };\n"
        "};\n"
        "const controller = new PluginSettingsController(fakeDoc, {}, { api });\n"
        "await controller.load();\n"
        "const plugin = { name: 'demo', title: 'Demo', version: '1.0.0', description: 'demo plugin' };\n"
        "const row = controller.renderPlugin(plugin);\n"
        "const inspectButton = row.children[2];\n"
        "await controller.inspect(plugin, row, inspectButton);\n"
        "const review = row.querySelector('.plugin-review');\n"
        "const installButton = review.querySelectorAll('button').find((b) => b.textContent === '确认安装');\n"
        "installButton.onclick();\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "switchSettingsTab(fakeDoc, 'plugins');\n"
        "console.log(JSON.stringify({\n"
        "  children: row.children.length,\n"
        "  installText: installButton.textContent,\n"
        "  panelHidden: fakeDoc.getElementById('pluginsCfgPanel').classList.contains('hidden'),\n"
        "  tabActive: fakeDoc.getElementById('settingsTabPlugins').classList.contains('active'),\n"
        "  modelHidden: fakeDoc.getElementById('modelCfgBody').classList.contains('hidden'),\n"
        "  calls: calls.map((c) => c.url)\n"
        "}));\n"
    )
    assert out["children"] == 4
    assert out["installText"] == "已安装"
    assert out["panelHidden"] is False
    assert out["tabActive"] is True
    assert out["modelHidden"] is True
    assert out["calls"] == [
        "/api/plugins/sources",
        "/api/plugins/market?source=file%3A%2F%2F%2Fmarket.json",
        "/api/plugins/inspect",
        "/api/plugins/install",
    ]


def test_open_plugins_settings_tab_sets_app_inert() -> None:
    out = run_web_module(
        "import fs from 'node:fs';\n"
        f"const src = fs.readFileSync(new URL('app.js', {STATIC_URI!r}), 'utf8');\n"
        "const grab = (sig) => { const s = src.indexOf(sig); let d = 0, i = src.indexOf('{', s); for (; i < src.length; i++) { if (src[i] === '{') d++; else if (src[i] === '}' && --d === 0) return src.slice(s, i + 1); } throw new Error(sig); };\n"
        "const IDS = { appView: 'appView' };\n"
        "const byId = (doc, id) => doc.getElementById(id);\n"
        "const switchSettingsTab = () => {};\n"
        "const cls = new Function('byId', 'IDS', 'switchSettingsTab', 'return class T {' +\n"
        "  grab('syncInert() {') + grab('openSettingsTab(tab) {') + '}');\n"
        "const app = new (cls(byId, IDS, switchSettingsTab))();\n"
        "app.doc = fakeDoc;\n"
        "app.isMobile = () => false;\n"
        "app.palette = { isOpen: () => false };\n"
        "app.wsDrawer = { isRollbackOpen: () => false };\n"
        "app.dashboard = { isOpen: () => false };\n"
        "let loaded = 0;\n"
        "app.pluginSettings = { load: async () => { loaded += 1; } };\n"
        "app.modelSettings = { els: { overlay: fakeDoc.getElementById('modelCfgOverlay') }, open: async () => {} };\n"
        "fakeDoc.getElementById('modelCfgOverlay').classList.add('hidden');\n"
        "fakeDoc.getElementById('appView').inert = false;\n"
        "fakeDoc.querySelector = () => null;\n"
        "app.openSettingsTab('plugins');\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "process.stdout.write(JSON.stringify({\n"
        "  overlayOpen: !fakeDoc.getElementById('modelCfgOverlay').classList.contains('hidden'),\n"
        "  appInert: Boolean(fakeDoc.getElementById('appView').inert),\n"
        "  loaded,\n"
        "}));"
    )
    assert out == {"overlayOpen": True, "appInert": True, "loaded": 1}
