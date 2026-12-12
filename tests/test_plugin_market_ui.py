from __future__ import annotations

from support import STATIC_URI, run_web_module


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
        "const installButton = row.children[4];\n"
        "await controller.install('plan-1', installButton);\n"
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
    assert out["children"] == 5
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
