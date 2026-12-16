"""Issue #24 Node DOM contracts: composer mode toggle and pending queue bar."""

from __future__ import annotations

import json

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_composer_mode_toggle_persistence_and_keyboard_modes() -> None:
    out = _run_node(
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        f"import {{ bindComposerEvents }} from '{_STATIC}bindings.js';\n"
        f"import {{ readSendMode, writeSendMode }} from '{_STATIC}store.js';\n"
        "const storeMap = new Map();\n"
        "fakeDoc.getElementById('decisionBar').classList.add('hidden');\n"
        "globalThis.localStorage = {\n"
        "  getItem: (k) => (storeMap.has(k) ? storeMap.get(k) : null),\n"
        "  setItem: (k, v) => { storeMap.set(k, String(v)); },\n"
        "};\n"
        "const sentBodies = [];\n"
        "const mk = () => makeComposer(ComposerController, {\n"
        "  currentThread: () => 'web:q',\n"
        "  api: async (_url, opt) => {\n"
        "    sentBodies.push(JSON.parse(opt.body));\n"
        "    const body = { ok: true, task_id: 't1', queued: true };\n"
        "    return { ok: true, json: async () => body };\n"
        "  },\n"
        "});\n"
        "const c1 = mk();\n"
        "bindComposerEvents(fakeDoc, c1, { handleSlashKey: () => false }, {\n"
        "  currentThread: () => 'web:q', generation: () => 1,\n"
        "});\n"
        "const defaultMode = c1.sendMode;\n"
        "const defaultLabel = c1.modeToggle.textContent;\n"
        "c1.modeToggle.onclick();\n"
        "const afterToggle = c1.sendMode;\n"
        "const toggleLabel = c1.modeToggle.textContent;\n"
        "const persisted = readSendMode();\n"
        "const c2 = mk();\n"
        "const restored = c2.sendMode;\n"
        "bindComposerEvents(fakeDoc, c2, { handleSlashKey: () => false }, {\n"
        "  currentThread: () => 'web:q', generation: () => 1,\n"
        "});\n"
        "const key = (opt) => {\n"
        "  let prevented = false;\n"
        "  c2.input.listeners.keydown({\n"
        "    key: 'Enter', shiftKey: false, metaKey: false, ctrlKey: false,\n"
        "    isComposing: false, ...opt,\n"
        "    preventDefault: () => { prevented = true; },\n"
        "  });\n"
        "  return prevented;\n"
        "};\n"
        "c2.input.value = 'plain enter';\n"
        "key({});\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "c2.input.value = 'mod enter';\n"
        "const modPrevented = key({ ctrlKey: true });\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "c2.input.value = 'approval visible';\n"
        "fakeDoc.getElementById('decisionBar').classList.remove('hidden');\n"
        "const approvePrevented = key({ metaKey: true });\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const shiftPrevented = key({ shiftKey: true });\n"
        "writeSendMode('steer');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  defaultMode, defaultLabel, afterToggle, toggleLabel,\n"
        "  persisted, restored,\n"
        "  modes: sentBodies.map((b) => b.send_mode),\n"
        "  modPrevented, approvePrevented, shiftPrevented,\n"
        "}));"
    )
    assert out["defaultMode"] == "steer"
    assert out["defaultLabel"] == "模式：立即插话 ▾"
    assert out["afterToggle"] == "queue"
    assert out["toggleLabel"] == "模式：排队 ▾"
    assert out["persisted"] == "queue"
    assert out["restored"] == "queue"
    assert out["modes"] == ["queue", "steer", "steer"]
    assert out["modPrevented"] is True
    assert out["approvePrevented"] is True
    assert out["shiftPrevented"] is False


def test_queue_bar_list_expand_edit_delete_steer_and_events() -> None:
    out = _run_node(
        f"import {{ QueueBar }} from '{_STATIC}queue_bar.js';\n"
        "let items = [\n"
        "  { task_id: 'q1', prompt: 'A'.repeat(120),\n"
        "    created_at: 't1', position: 1 },\n"
        "  { task_id: 'q2', prompt: 'second message',\n"
        "    created_at: 't2', position: 2 },\n"
        "];\n"
        "let running = 't_run';\n"
        "const calls = [];\n"
        "const api = async (url, opt = {}) => {\n"
        "  if (url.includes('/queue?')) {\n"
        "    calls.push('GET ' + url);\n"
        "    return { ok: true, json: async () => ({\n"
        "      ok: true, running_task_id: running,\n"
        "      items: items.map((it, i) => ({ ...it, position: i + 1 })),\n"
        "    }) };\n"
        "  }\n"
        "  const body = JSON.parse(opt.body);\n"
        "  calls.push([body.action, body.target, body.text || '',\n"
        "    body.specialist].join(':'));\n"
        "  if (body.action === 'queue_edit') {\n"
        "    items = items.map((it) => it.task_id === body.target\n"
        "      ? { ...it, prompt: body.text } : it);\n"
        "  } else if (body.action === 'queue_delete') {\n"
        "    items = items.filter((it) => it.task_id !== body.target);\n"
        "  } else if (body.action === 'queue_steer') {\n"
        "    items = items.filter((it) => it.task_id !== body.target);\n"
        "  }\n"
        "  return { ok: true, json: async () => ({ ok: true }) };\n"
        "};\n"
        "const bar = new QueueBar(fakeDoc, {\n"
        "  api, currentThread: () => 'web:q',\n"
        "  currentSpecialist: () => 'coder',\n"
        "});\n"
        "await bar.refresh();\n"
        "const hiddenEmpty = bar.root.classList.contains('hidden');\n"
        "const firstBtn = bar.root.querySelector('.queue-preview-btn');\n"
        "const firstPreview = firstBtn.textContent;\n"
        "bar.root.querySelector('.queue-preview-btn').onclick();\n"
        "const fullEl = bar.root.querySelector('.queue-full-text');\n"
        "const fullText = fullEl.textContent;\n"
        "bar.root.querySelector('.queue-edit-btn').onclick();\n"
        "const input = bar.root.querySelector('.queue-edit-input');\n"
        "const initialValLen = input.value.length;\n"
        "input.value = 'edited first';\n"
        "bar.root.querySelector('.queue-save-btn').onclick();\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const steerDisabledWhenRunning =\n"
        "  bar.root.querySelector('.queue-steer-btn').disabled;\n"
        "bar.root.querySelector('.queue-del-btn').onclick();\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "running = '';\n"
        "bar.onEvent({\n"
        "  kind: 'state_sync', payload: { state: 'queue_updated' },\n"
        "});\n"
        "await new Promise((r) => setTimeout(r, 150));\n"
        "const steerDisabledIdle =\n"
        "  bar.root.querySelector('.queue-steer-btn').disabled;\n"
        "running = 't_run2';\n"
        "await bar.refresh();\n"
        "bar.root.querySelector('.queue-steer-btn').onclick();\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const hiddenAfterDrain = bar.root.classList.contains('hidden');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  hiddenEmpty, previewLen: firstPreview.length,\n"
        "  fullLen: fullText.length,\n"
        "  initialValLen, steerDisabledWhenRunning, steerDisabledIdle,\n"
        "  hiddenAfterDrain, calls,\n"
        "}));"
    )
    assert out["hiddenEmpty"] is False
    assert out["previewLen"] <= 85
    assert out["fullLen"] == 120
    assert out["initialValLen"] == 120
    assert out["steerDisabledWhenRunning"] is False
    assert out["steerDisabledIdle"] is True
    assert out["hiddenAfterDrain"] is True
    assert any(
        c == "queue_edit:q1:edited first:coder" for c in out["calls"]
    ), out["calls"]
    assert "queue_delete:q1::coder" in out["calls"]
    assert "queue_steer:q2::coder" in out["calls"]
    assert any("/queue?specialist=coder" in c for c in out["calls"])


def test_queue_bar_xss_never_writes_untrusted_innerhtml() -> None:
    evil = '<img src=x onerror=alert(1)><script>alert(1)</script>' + "x" * 90
    out = _run_node(
        "const writes = [];\n"
        "const desc = Object.getOwnPropertyDescriptor(\n"
        "  FakeEl.prototype, 'innerHTML');\n"
        "Object.defineProperty(FakeEl.prototype, 'innerHTML', {\n"
        "  get() { return desc.get.call(this); },\n"
        "  set(v) { writes.push(String(v)); desc.set.call(this, v); },\n"
        "});\n"
        f"import {{ QueueBar }} from '{_STATIC}queue_bar.js';\n"
        f"const payload = {json.dumps(evil)};\n"
        "const bar = new QueueBar(fakeDoc, {\n"
        "  currentThread: () => 'web:x', currentSpecialist: () => 'main',\n"
        "  api: async () => ({ ok: true, json: async () => ({\n"
        "    ok: true, running_task_id: 't1',\n"
        "    items: [{ task_id: 'q1', prompt: payload,\n"
        "      created_at: 't', position: 1 }],\n"
        "  }) }),\n"
        "});\n"
        "await bar.refresh();\n"
        "bar.root.querySelector('.queue-preview-btn').onclick();\n"
        "bar.root.querySelector('.queue-edit-btn').onclick();\n"
        "const all = writes.join('\\n') + '\\n' + bar.root.innerHTML;\n"
        "const tags = all.match(/<[a-zA-Z][^>]*>/g) || [];\n"
        "process.stdout.write(JSON.stringify({\n"
        "  innerWrites: writes.length,\n"
        "  hasImg: all.includes('<img'),\n"
        "  hasScript: all.includes('<script'),\n"
        "  badTag: tags.some((t) => /\\\\son\\\\w+\\\\s*=/i.test(t)),\n"
        "  inputVal: bar.root.querySelector('.queue-edit-input').value,\n"
        "}));"
    )
    assert out["innerWrites"] == 0
    assert out["hasImg"] is False
    assert out["hasScript"] is False
    assert out["badTag"] is False
    assert out["inputVal"] == evil


def test_queue_bar_preserves_edit_textarea_focus_ime_and_shortcuts() -> None:
    out = _run_node(
        f"import {{ QueueBar }} from '{_STATIC}queue_bar.js';\n"
        "let items = [\n"
        "  { task_id: 'q1', prompt: 'original', position: 1 },\n"
        "  { task_id: 'q2', prompt: 'second', position: 2 },\n"
        "];\n"
        "const calls = [];\n"
        "const api = async (url, opt = {}) => {\n"
        "  if (url.includes('/queue?')) {\n"
        "    return { ok: true, json: async () => ({\n"
        "      ok: true, running_task_id: 't_run', specialist_busy: false,\n"
        "      items: items.map((it, i) => ({ ...it, position: i + 1 })),\n"
        "    }) };\n"
        "  }\n"
        "  const body = JSON.parse(opt.body);\n"
        "  calls.push(body.action + ':' + body.text);\n"
        "  if (body.action === 'queue_edit') {\n"
        "    items = items.map((it) => it.task_id === body.target\n"
        "      ? { ...it, prompt: body.text } : it);\n"
        "  }\n"
        "  return { ok: true, json: async () => ({ ok: true }) };\n"
        "};\n"
        "const bar = new QueueBar(fakeDoc, {\n"
        "  api, currentThread: () => 'web:q', currentSpecialist: () => 'main',\n"
        "});\n"
        "await bar.refresh();\n"
        "bar.root.querySelector('.queue-edit-btn').onclick();\n"
        "const ta1 = bar.root.querySelector('.queue-edit-input');\n"
        "ta1.focus();\n"
        "ta1.value = '编辑中的中文草稿';\n"
        "ta1.oninput();\n"
        "bar.onEvent({ kind: 'state_sync', payload: { state: 'queue_updated' } });\n"
        "bar.onEvent({ kind: 'final', payload: {} });\n"
        "await new Promise((r) => setTimeout(r, 160));\n"
        "const ta2 = bar.root.querySelector('.queue-edit-input');\n"
        "const sameNode = ta1 === ta2;\n"
        "const focusKept = fakeDoc.activeElement === ta2;\n"
        "const draftKept = ta2.value === '编辑中的中文草稿';\n"
        "let imeSaved = false;\n"
        "ta2.onkeydown({ key: 'Enter', ctrlKey: true, isComposing: true,\n"
        "  preventDefault() { imeSaved = true; } });\n"
        "const imeBlocked = !imeSaved && calls.length === 0;\n"
        "ta2.onkeydown({ key: 'Enter', metaKey: true, isComposing: false,\n"
        "  preventDefault() {} });\n"
        "await new Promise((r) => setTimeout(r, 20));\n"
        "const savedViaModEnter = calls.includes('queue_edit:编辑中的中文草稿');\n"
        "bar.root.querySelector('.queue-edit-btn').onclick();\n"
        "const ta3 = bar.root.querySelector('.queue-edit-input');\n"
        "ta3.value = 'discard me';\n"
        "ta3.oninput();\n"
        "ta3.onkeydown({ key: 'Escape', preventDefault() {} });\n"
        "const cancelled = !bar.root.querySelector('.queue-edit-input')\n"
        "  && bar.root.querySelector('.queue-full-text').textContent === '编辑中的中文草稿';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  sameNode, focusKept, draftKept, imeBlocked, savedViaModEnter, cancelled,\n"
        "}));"
    )
    assert out["sameNode"] is True
    assert out["focusKept"] is True
    assert out["draftKept"] is True
    assert out["imeBlocked"] is True
    assert out["savedViaModEnter"] is True
    assert out["cancelled"] is True


def test_queue_bar_shows_busy_elsewhere_hint() -> None:
    out = _run_node(
        f"import {{ QueueBar }} from '{_STATIC}queue_bar.js';\n"
        "const bar = new QueueBar(fakeDoc, {\n"
        "  currentThread: () => 'web:q', currentSpecialist: () => 'coder',\n"
        "  api: async () => ({ ok: true, json: async () => ({\n"
        "    ok: true, running_task_id: '', specialist_busy: true,\n"
        "    items: [{ task_id: 'q1', prompt: 'x', position: 1 }],\n"
        "  }) }),\n"
        "});\n"
        "await bar.refresh();\n"
        "process.stdout.write(JSON.stringify({ hint: bar.hintText() }));"
    )
    assert "等本卡当前任务收尾后按序执行" in out["hint"]
