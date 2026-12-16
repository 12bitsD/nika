"""Stage 2 model & connections settings UI: ChatGPT OAuth, providers, picker, routes."""

from __future__ import annotations

from tests.support import REPO_ROOT
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_model_settings_html_sections_and_routing_placement() -> None:
    html = (REPO_ROOT / "src/nika/web/static/index.html").read_text(encoding="utf-8")
    conn_pos = html.index('id="mcConnTitle"')
    models_pos = html.index('id="mcModelsTitle"')
    routing_pos = html.index('id="mcRoutingTitle"')
    dreaming_pos = html.index('id="dreamingModelSelect"')
    skills_pos = html.index('id="skillsCfgPanel"')
    assert conn_pos < models_pos < routing_pos < dreaming_pos < skills_pos
    assert 'id="mcChatgptPasteDetails"' in html
    assert 'type="password"' in html
    assert 'id="settingsTabSkills"' in html


def test_chatgpt_login_poll_connected_and_cancel_on_close() -> None:
    out = _run_node(
        f"import {{ ModelSettingsController }} from '{_STATIC}model_settings.js';\n"
        "const calls = [];\n"
        "const opened = [];\n"
        "const timers = new Map();\n"
        "const cleared = [];\n"
        "let timerId = 0;\n"
        "let pollState = 'idle';\n"
        "const api = async (url, opt = {}) => {\n"
        "  const method = opt.method || 'GET';\n"
        "  calls.push(method + ' ' + url + ' ' + (opt.body || ''));\n"
        "  if (url === '/api/auth/chatgpt/login' && method === 'POST') {\n"
        "    return { ok: true, status: 200, json: async () => ({ ok: true, authorize_url: 'https://auth.openai.com/authorize?x=1', redirect_uri: 'http://127.0.0.1:1455/auth/callback' }) };\n"
        "  }\n"
        "  if (url === '/api/auth/chatgpt/login/status') {\n"
        "    return { ok: true, status: 200, json: async () => ({ ok: true, status: pollState }) };\n"
        "  }\n"
        "  if (url === '/api/auth/chatgpt') {\n"
        "    const conn = pollState === 'connected';\n"
        "    return { ok: true, status: 200, json: async () => ({ ok: true, connected: conn, email: conn ? 'boss@example.com' : '', plan_usage_enabled: conn, login_status: pollState }) };\n"
        "  }\n"
        "  if (url === '/api/providers') {\n"
        "    return { ok: true, status: 200, json: async () => ([{ name: 'chatgpt', protocol: 'openai-responses', base_url: 'https://api.openai.com/v1', auth_mode: 'chatgpt', connected: true, source: 'overlay', editable: false }]) };\n"
        "  }\n"
        "  return { ok: true, status: 200, json: async () => ({ ok: true, default: '', models: [], providers: [], routes: [] }) };\n"
        "};\n"
        "const ctl = new ModelSettingsController(fakeDoc, {}, {\n"
        "  api,\n"
        "  openWindow: (u) => opened.push(u),\n"
        "  setInterval: (fn, ms) => { timerId += 1; timers.set(timerId, { fn, ms }); return timerId; },\n"
        "  clearInterval: (id) => { cleared.push(id); timers.delete(id); },\n"
        "});\n"
        "await ctl.refresh();\n"
        "const loginBtn = ctl.els.chatgptActions.querySelector('#mcChatgptLoginBtn') || ctl.els.chatgptActions.children[0];\n"
        "const idleLabel = loginBtn.textContent;\n"
        "loginBtn.onclick();\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const waitingVisible = !ctl.els.chatgptWaiting.classList.contains('hidden');\n"
        "const pollMs = [...timers.values()][0]?.ms;\n"
        "ctl.els.chatgptReopenBtn.onclick();\n"
        "pollState = 'connected';\n"
        "await ctl.pollChatgptStatus();\n"
        "const descAfter = ctl.els.chatgptDesc.textContent;\n"
        "const badgeVisible = !ctl.els.chatgptBadge.classList.contains('hidden');\n"
        "const noticeVisible = !ctl.els.chatgptNotice.classList.contains('hidden');\n"
        "const timersAfterConnect = timers.size;\n"
        "ctl.els.chatgptNoticeClose.onclick();\n"
        "const noticeDismissed = ctl.els.chatgptNotice.classList.contains('hidden');\n"
        "ctl.chatgpt.login_status = 'waiting';\n"
        "ctl.close();\n"
        "const cancelCalled = calls.some((c) => c.includes('POST /api/auth/chatgpt/login/cancel'));\n"
        "process.stdout.write(JSON.stringify({\n"
        "  idleLabel, opened, waitingVisible, pollMs, descAfter, badgeVisible,\n"
        "  noticeVisible, timersAfterConnect, noticeDismissed, cancelCalled, cleared, calls,\n"
        "}));"
    )
    assert out["idleLabel"] == "Continue with ChatGPT"
    assert out["opened"] == [
        "https://auth.openai.com/authorize?x=1",
        "https://auth.openai.com/authorize?x=1",
    ]
    assert out["waitingVisible"] is True
    assert out["pollMs"] == 1500
    assert "boss@example.com" in out["descAfter"]
    assert out["badgeVisible"] is True
    assert out["noticeVisible"] is True
    assert out["timersAfterConnect"] == 0
    assert out["noticeDismissed"] is True
    assert out["cancelCalled"] is True


def test_chatgpt_paste_callback_and_enable_plan_consent() -> None:
    out = _run_node(
        f"import {{ ModelSettingsController }} from '{_STATIC}model_settings.js';\n"
        "const calls = [];\n"
        "const api = async (url, opt = {}) => {\n"
        "  const method = opt.method || 'GET';\n"
        "  calls.push(method + ' ' + url + ' ' + (opt.body || ''));\n"
        "  if (url === '/api/auth/chatgpt/login/complete') {\n"
        "    return { ok: true, status: 200, json: async () => ({ ok: true, status: 'connected', email: 'u@e.com', plan_usage_enabled: false }) };\n"
        "  }\n"
        "  if (url === '/api/auth/chatgpt') {\n"
        "    return { ok: true, status: 200, json: async () => ({ ok: true, connected: true, email: 'u@e.com', plan_usage_enabled: false, login_status: 'idle' }) };\n"
        "  }\n"
        "  if (url === '/api/auth/chatgpt/login') {\n"
        "    return { ok: true, status: 200, json: async () => ({ ok: true, authorize_url: 'https://auth.openai.com/consent', redirect_uri: 'http://127.0.0.1:1455/auth/callback' }) };\n"
        "  }\n"
        "  return { ok: true, status: 200, json: async () => ({ ok: true, default: '', models: [], providers: [], routes: [] }) };\n"
        "};\n"
        "const ctl = new ModelSettingsController(fakeDoc, {}, {\n"
        "  api, openWindow: () => {}, setInterval: () => 1, clearInterval: () => {},\n"
        "});\n"
        "ctl.els.chatgptCallbackUrl.value = 'http://127.0.0.1:1455/auth/callback?code=abc&state=xyz';\n"
        "await ctl.completeChatgptCallback();\n"
        "const warnText = ctl.els.chatgptDesc.textContent;\n"
        "const consentBtn = ctl.els.chatgptActions.children[0];\n"
        "const consentLabel = consentBtn.textContent;\n"
        "consentBtn.onclick();\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "process.stdout.write(JSON.stringify({ warnText, consentLabel, calls }));"
    )
    assert "尚未授权使用 ChatGPT 套餐额度" in out["warnText"]
    assert out["consentLabel"] == "开启套餐授权"
    complete_call = next(c for c in out["calls"] if "/login/complete" in c)
    assert "callback_url" in complete_call and "code=abc" in complete_call
    login_call = next(c for c in out["calls"] if "POST /api/auth/chatgpt/login " in c)
    assert '"force_consent":true' in login_call


def test_add_api_provider_quick_add_chatgpt_model_test_and_routes() -> None:
    out = _run_node(
        f"import {{ ModelSettingsController, formatContextWindow, parseContextWindow, "
        f"protocolLabel, providerHost, presetValues, specialistLabel, filterModelDetails "
        f"}} from '{_STATIC}model_settings.js';\n"
        "const calls = [];\n"
        "const added = [];\n"
        "let testOk = true;\n"
        "const api = async (url, opt = {}) => {\n"
        "  const method = opt.method || 'GET';\n"
        "  calls.push(method + ' ' + url + ' ' + (opt.body || ''));\n"
        "  if (url === '/api/providers' && method === 'GET') {\n"
        "    return { ok: true, status: 200, json: async () => ([\n"
        "      { name: 'chatgpt', protocol: 'openai-responses', base_url: 'https://api.openai.com/v1', auth_mode: 'chatgpt', connected: true, source: 'overlay', editable: false },\n"
        "      { name: 'gw', protocol: 'openai', base_url: 'https://gw.example.com/v1', auth_mode: 'api_key', has_api_key: true, connected: true, source: 'overlay', editable: true },\n"
        "    ]) };\n"
        "  }\n"
        "  if (url === '/api/auth/chatgpt') {\n"
        "    return { ok: true, status: 200, json: async () => ({ ok: true, connected: true, email: 'u@e.com', plan_usage_enabled: true, login_status: 'idle' }) };\n"
        "  }\n"
        "  if (url.startsWith('/api/models/remote')) {\n"
        "    return { ok: true, status: 200, json: async () => ({\n"
        "      ok: true, models: ['gpt-5.2-codex', 'gpt-5.2'],\n"
        "      details: [\n"
        "        { id: 'gpt-5.2-codex', display_name: 'GPT-5.2 Codex', context_window: 272000, vision: true },\n"
        "        { id: 'gpt-5.2', display_name: 'GPT-5.2', context_window: 1000000, vision: true },\n"
        "      ],\n"
        "    }) };\n"
        "  }\n"
        "  if (url.startsWith('/api/models/') && method === 'PUT') {\n"
        "    const alias = decodeURIComponent(url.split('/api/models/')[1]);\n"
        "    added.push({ alias, model_id: 'gpt-5.2-codex', provider: 'chatgpt', vision: true, fallback: '', context_window: 272000, usable: true });\n"
        "    return { ok: true, status: 200, json: async () => ({ ok: true, default: 'fast', models: [{ alias: 'fast', model_id: 'm', provider: 'gw', context_window: 128000, usable: true }, ...added], providers: [{ name: 'gw' }, { name: 'chatgpt', auth: 'chatgpt' }] }) };\n"
        "  }\n"
        "  if (url === '/api/models/test') {\n"
        "    return testOk\n"
        "      ? { ok: true, status: 200, json: async () => ({ ok: true, latency_ms: 812 }) }\n"
        "      : { ok: true, status: 200, json: async () => ({ ok: false, error: 'ChatGPT 套餐共享用量已达上限，请前往 ChatGPT 设置' }) };\n"
        "  }\n"
        "  if (url === '/api/models/routes' && method === 'GET') {\n"
        "    return { ok: true, status: 200, json: async () => ({ ok: true, routes: [\n"
        "      { specialist: 'main', alias: '', configured_alias: 'fast', effective_alias: 'fast', model_id: 'm' },\n"
        "      { specialist: 'coder', alias: '', configured_alias: 'fast', effective_alias: 'fast', model_id: 'm' },\n"
        "      { specialist: 'dreaming', alias: '', configured_alias: 'fast', effective_alias: 'fast', model_id: 'm' },\n"
        "    ] }) };\n"
        "  }\n"
        "  if (url === '/api/models/routes' && method === 'POST') {\n"
        "    return { ok: true, status: 200, json: async () => ({ ok: true, routes: [\n"
        "      { specialist: 'main', alias: '', effective_alias: 'fast' },\n"
        "      { specialist: 'coder', alias: 'gpt-5.2-codex', effective_alias: 'gpt-5.2-codex' },\n"
        "    ] }) };\n"
        "  }\n"
        "  if (url.startsWith('/api/models?')) {\n"
        "    return { ok: true, status: 200, json: async () => ({\n"
        "      ok: true, default: 'fast',\n"
        "      models: [{ alias: 'fast', model_id: 'm', provider: 'gw', context_window: 128000, usable: true }, ...added],\n"
        "      providers: [{ name: 'gw' }, { name: 'chatgpt', auth: 'chatgpt' }],\n"
        "    }) };\n"
        "  }\n"
        "  return { ok: true, status: 200, json: async () => ({ ok: true }) };\n"
        "};\n"
        "const ctl = new ModelSettingsController(fakeDoc, {}, { api, confirm: () => true });\n"
        "await ctl.refresh();\n"
        # 1. Add API provider form + preset autofill.
        "ctl.els.addProviderBtn.onclick();\n"
        "const formOpened = !ctl.els.providerForm.classList.contains('hidden');\n"
        "ctl.els.providerPreset.value = 'anthropic';\n"
        "ctl.onProviderPreset();\n"
        "const presetUrl = ctl.els.providerBaseUrl.value;\n"
        "const presetName = ctl.els.providerName.value;\n"
        "ctl.els.providerApiKey.value = 'sk-ant-secret';\n"
        "await ctl.saveProvider();\n"
        # 2. Open picker for ChatGPT and one-click add first remote model.
        "await ctl.openModelPicker('chatgpt');\n"
        "const remoteText = ctl.els.remoteList.textContent;\n"
        "await ctl.quickAddRemote(ctl.remoteDetails[0]);\n"
        "const afterAddText = ctl.els.remoteList.textContent;\n"
        # 3. Test model ok + error.
        "await ctl.testModel('gpt-5.2-codex');\n"
        "const okResult = ctl._testStates.get('gpt-5.2-codex');\n"
        "testOk = false;\n"
        "await ctl.testModel('gpt-5.2-codex');\n"
        "const errResult = ctl._testStates.get('gpt-5.2-codex');\n"
        # 4. Specialist route switch.
        "const coderSelect = ctl.els.routesGrid.querySelectorAll('select').find((s) => s.dataset.specialist === 'coder');\n"
        "coderSelect.value = 'gpt-5.2-codex';\n"
        "coderSelect.listeners.change();\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const defaultFirstOpt = ctl.els.routesGrid.querySelectorAll('select')[0].children[0].textContent;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  formOpened, presetUrl, presetName, remoteText, afterAddText, okResult, errResult,\n"
        "  defaultFirstOpt, calls,\n"
        "  helpers: {\n"
        "    c272: formatContextWindow(272000), c1m: formatContextWindow(1000000),\n"
        "    parsed: parseContextWindow('128000'), bad: parseContextWindow('10'),\n"
        "    pResp: protocolLabel('openai-responses'), pChat: protocolLabel('openai'), pAnt: protocolLabel('anthropic'),\n"
        "    host: providerHost('https://api.openai.com/v1'),\n"
        "    preset: presetValues('anthropic').baseUrl,\n"
        "    role: specialistLabel('coder'),\n"
        "    filtered: filterModelDetails([{ id: 'gpt-5.2-codex', display_name: 'Codex' }, { id: 'kimi-k3', display_name: 'K3' }], 'codex').length,\n"
        "  },\n"
        "}));"
    )
    assert out["formOpened"] is True
    assert out["presetUrl"] == "https://api.anthropic.com"
    assert out["presetName"] == "anthropic"
    put_prov = next(c for c in out["calls"] if c.startswith("PUT /api/providers/anthropic "))
    assert '"protocol":"anthropic"' in put_prov
    assert '"base_url":"https://api.anthropic.com"' in put_prov
    assert "GPT-5.2 Codex" in out["remoteText"]
    assert "272K" in out["remoteText"]
    assert "1M" in out["remoteText"]
    put_model = next(c for c in out["calls"] if c.startswith("PUT /api/models/gpt-5.2-codex "))
    assert '"provider":"chatgpt"' in put_model
    assert '"context_window":272000' in put_model
    assert "✓ 已添加" in out["afterAddText"]
    assert out["okResult"]["text"] == "✓ 0.8s"
    assert out["errResult"]["ok"] is False
    assert "用量" in out["errResult"]["error"]
    assert out["defaultFirstOpt"] == "跟随默认 (fast)"
    route_call = next(c for c in out["calls"] if c.startswith("POST /api/models/routes "))
    assert '"specialist":"coder"' in route_call
    assert '"alias":"gpt-5.2-codex"' in route_call
    assert out["helpers"] == {
        "c272": "272K",
        "c1m": "1M",
        "parsed": 128000,
        "bad": None,
        "pResp": "Responses",
        "pChat": "Chat Completions",
        "pAnt": "Anthropic",
        "host": "api.openai.com",
        "preset": "https://api.anthropic.com",
        "role": "编码 (coder)",
        "filtered": 1,
    }
