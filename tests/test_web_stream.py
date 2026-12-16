"""Behavioral tests for incremental streaming, HTML preview, and smart scroll."""

from __future__ import annotations

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def test_stream_smooths_partial_fence_and_unconfirmed_table() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const results = {\n"
        "  oneTick: smoothStreamingText('Intro\\n\\n`'),\n"
        "  twoTicks: smoothStreamingText('Intro\\n\\n``'),\n"
        "  openFence: smoothStreamingText('```python\\ndef x():'),\n"
        "  pendingTable: smoothStreamingText('Hi\\n\\n| A | B |'),\n"
        "  tableDone: smoothStreamingText('| A |\\n|---|\\n| 1 |'),\n"
        "};\n"
        "process.stdout.write(JSON.stringify(results));"
    )
    assert out["oneTick"] == "Intro\n\n"
    assert out["twoTicks"] == "Intro\n\n"
    assert out["openFence"].rstrip().endswith("```")
    assert out["pendingTable"] == "Hi\n\n"
    assert "| 1 |" in out["tableDone"]


def test_stream_fence_ignores_info_string_inside_code_block() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const innerOpen = '```markdown\\n你可以这样写：\\n```python\\ncode...';\n"
        "const stillOpen = smoothStreamingText(innerOpen);\n"
        "const nested = '```markdown\\n示例：\\n```js\\nconsole.log(1)\\n```\\n';\n"
        "const closed = smoothStreamingText(nested + '结尾');\n"
        "const tilde = smoothStreamingText('~~~\\n```\\nbody');\n"
        "process.stdout.write(JSON.stringify({ nested, stillOpen, closed, tilde }));"
    )
    expected_open = "```markdown\n你可以这样写：\n```python\ncode...\n```"
    assert out["stillOpen"] == expected_open
    assert out["closed"] == out["nested"] + "结尾"
    assert out["tilde"] == "~~~\n```\nbody\n~~~"


def test_stream_keeps_pipe_operator_paragraph_visible() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  orExpr: smoothStreamingText('前言\\n\\n使用 a || b 表示或'),\n"
        "  tableRow: smoothStreamingText('前言\\n\\n| A | B |'),\n"
        "  trailingPipe: smoothStreamingText('前言\\n\\nA | B |'),\n"
        "}));"
    )
    assert out["orExpr"] == "前言\n\n使用 a || b 表示或"
    assert out["tableRow"] == "前言\n\n"
    assert out["trailingPipe"] == "前言\n\n"


def test_smooth_stream_ignores_fences_in_html_blocks_and_tab_code() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const pre = '<pre>\\n```\\nliteral\\n</pre>\\n\\nDone.';\n"
        "const div = '<div>\\n```\\nliteral\\n</div>\\n\\nDone.';\n"
        "const tab = 'Intro:\\n\\n\\t```\\n\\tnot a fence';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  pre: smoothStreamingText(pre),\n"
        "  div: smoothStreamingText(div),\n"
        "  tab: smoothStreamingText(tab),\n"
        "  fence: smoothStreamingText('```py\\ncode'),\n"
        "}));"
    )
    assert out["pre"] == "<pre>\n```\nliteral\n</pre>\n\nDone."
    assert out["div"] == "<div>\n```\nliteral\n</div>\n\nDone."
    assert out["tab"] == "Intro:\n\n\t```\n\tnot a fence"
    assert out["fence"] == "```py\ncode\n```"


def test_smooth_stream_preserves_list_fence_indent_and_nested_pre() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        "const list = '1. Step one\\n\\n   ```bash\\n   npm install';\n"
        "const smoothed = smoothStreamingText(list);\n"
        "const html = renderMarkdown.blocks(smoothed)\n"
        "  .map((b) => b.html).join('');\n"
        "const nestedPre = '- <pre>\\n  ```\\n  literal\\n  </pre>\\n\\nAfter para';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  smoothed,\n"
        "  codeBlocks: (html.match(/class=\"code-block\"/g) || []).length,\n"
        "  nestedPre: smoothStreamingText(nestedPre),\n"
        "}));"
    )
    assert out["smoothed"].endswith("\n   ```")
    assert out["codeBlocks"] == 1
    assert out["nestedPre"] == (
        "- <pre>\n  ```\n  literal\n  </pre>\n\nAfter para"
    )


def test_smooth_stream_handles_quote_close_and_inline_html_start() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const quote = '> ```js\\n> code\\n> ```\\n\\nExplanation paragraph.';\n"
        "const br = '<span>x</span>\\n```python\\n\\nflags = a |';\n"
        "const span = '<span>x</span>\\n````markdown\\n\\n```\\ninner\\n```\\n\\n' +\n"
        "  '````\\n\\nConclusion.';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  quote: smoothStreamingText(quote),\n"
        "  br: smoothStreamingText(br),\n"
        "  span: smoothStreamingText(span),\n"
        "}));"
    )
    assert out["quote"] == "> ```js\n> code\n> ```\n\nExplanation paragraph."
    assert out["br"] == "<span>x</span>\n```python\n\nflags = a |\n```"
    assert out["span"] == (
        "<span>x</span>\n````markdown\n\n```\ninner\n```\n\n````\n\nConclusion."
    )


def test_smart_scroll_does_not_snap_back_during_pending_user_scroll() -> None:
    out = _run_node(
        f"import {{ SmartScrollController }} from '{_STATIC}smart_scroll.js';\n"
        "const el = new FakeEl();\n"
        "el.clientHeight = 400;\n"
        "el.scrollHeight = 2000;\n"
        "const sc = new SmartScrollController(fakeDoc, el);\n"
        "sc.scrollToBottom();\n"
        "el.scrollTop = 1200;\n"
        "sc.follow();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  top: el.scrollTop, pinned: sc.pinned,\n"
        "  pill: !sc.pill.className.includes('hidden'),\n"
        "}));"
    )
    assert out["top"] == 1200
    assert out["pinned"] is False
    assert out["pill"] is True


def test_smooth_stream_tracks_wide_list_content_indent_fences() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const wide = '10. Example:\\n\\n    ```text\\n\\n    | col1 | col2 |';\n"
        "const closed = wide + '\\n    ```\\n\\nDone.';\n"
        "const nested = '- outer\\n  - inner\\n\\n    ```js\\n    const a = `';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  wide: smoothStreamingText(wide),\n"
        "  closed: smoothStreamingText(closed),\n"
        "  nested: smoothStreamingText(nested),\n"
        "}));"
    )
    assert out["wide"] == (
        "10. Example:\n\n    ```text\n\n    | col1 | col2 |\n    ```"
    )
    assert out["closed"] == (
        "10. Example:\n\n    ```text\n\n    | col1 | col2 |\n    ```\n\nDone."
    )
    assert out["nested"] == (
        "- outer\n  - inner\n\n    ```js\n    const a = `\n    ```"
    )


def test_smooth_stream_marker_fence_and_list_html_comments() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        "const marker = smoothStreamingText('- ```js\\n  console.log(1)');\n"
        "const blocks = renderMarkdown.blocks(marker).map((b) => b.html).join('');\n"
        "const quoteMarker = smoothStreamingText('- > ```js\\n  > code');\n"
        "const listPre = '10. item\\n\\n    <pre>\\n    ```\\n    raw\\n' +\n"
        "  '    </pre>\\n\\n    after';\n"
        "const comment = '<!--\\ncomment\\n\\n```not a fence\\n-->\\n\\nDone.';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  marker,\n"
        "  codeCount: (blocks.match(/class=\"code-block\"/g) || []).length,\n"
        "  quoteMarker,\n"
        "  listPre: smoothStreamingText(listPre),\n"
        "  comment: smoothStreamingText(comment),\n"
        "}));"
    )
    assert out["marker"] == "- ```js\n  console.log(1)\n  ```"
    assert out["codeCount"] == 1
    assert out["quoteMarker"] == "- > ```js\n  > code\n  > ```"
    assert out["listPre"] == (
        "10. item\n\n    <pre>\n    ```\n    raw\n    </pre>\n\n    after"
    )
    assert out["comment"] == "<!--\ncomment\n\n```not a fence\n-->\n\nDone."


def test_smart_scroll_reads_back_clamped_scroll_top() -> None:
    out = _run_node(
        f"import {{ SmartScrollController }} from '{_STATIC}smart_scroll.js';\n"
        "const el = new FakeEl();\n"
        "el.clientHeight = 400;\n"
        "el.scrollHeight = 2000;\n"
        "let top = 0;\n"
        "Object.defineProperty(el, 'scrollTop', {\n"
        "  get: () => top,\n"
        "  set: (v) => { top = Math.min(v, el.scrollHeight - el.clientHeight); },\n"
        "});\n"
        "const sc = new SmartScrollController(fakeDoc, el);\n"
        "sc.scrollToBottom();\n"
        "el.scrollHeight = 2120;\n"
        "sc.follow();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  top: el.scrollTop, pinned: sc.pinned,\n"
        "  pillHidden: sc.pill.className.includes('hidden'),\n"
        "}));"
    )
    assert out["top"] == 1720
    assert out["pinned"] is True
    assert out["pillHidden"] is True


def test_smooth_stream_reopens_fence_on_container_exit() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const quoteDone = '> ```js\\n> code\\n```\\nnew paragraph\\n```\\n\\ndone';\n"
        "const quoteMid = '> ```js\\n> code\\n```\\nnew paragraph';\n"
        "const listDone = '- item\\n\\n  ```js\\n  code\\n- ```\\n  inner\\n' +\n"
        "  '  ```\\n\\ndone';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  quoteDone: smoothStreamingText(quoteDone),\n"
        "  quoteMid: smoothStreamingText(quoteMid),\n"
        "  listDone: smoothStreamingText(listDone),\n"
        "}));"
    )
    assert out["quoteDone"] == (
        "> ```js\n> code\n```\nnew paragraph\n```\n\ndone"
    )
    assert out["quoteMid"] == "> ```js\n> code\n```\nnew paragraph\n```"
    assert out["listDone"] == (
        "- item\n\n  ```js\n  code\n- ```\n  inner\n  ```\n\ndone"
    )


def test_smooth_stream_quote_list_fences_and_type7_html() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const qList = '> - item\\n>\\n>   ```js\\n>   code\\n> - next item';\n"
        "const nestedQ = '> - item\\n>   > ```js\\n>   > code\\n>   after outer';\n"
        "const type7 = '<span>\\n```\\nliteral\\n</span>\\n\\nAfter';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  qList: smoothStreamingText(qList),\n"
        "  nestedQ: smoothStreamingText(nestedQ),\n"
        "  type7: smoothStreamingText(type7),\n"
        "}));"
    )
    assert out["qList"] == "> - item\n>\n>   ```js\n>   code\n> - next item"
    assert out["nestedQ"] == (
        "> - item\n>   > ```js\n>   > code\n>   after outer"
    )
    assert out["type7"] == "<span>\n```\nliteral\n</span>\n\nAfter"


def test_smooth_stream_literal_container_fences_and_list_blank_exit() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const literal = '```markdown\\n- item\\n- ```\\nstill code\\n```\\n\\n' +\n"
        "  'Explanation 1.\\n\\nExplanation 2.';\n"
        "const blankExit = '- ```js\\n  foo\\n\\nbar';\n"
        "const quoteBlankExit = '> - ```js\\n>   foo\\n>\\n> bar';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  literal: smoothStreamingText(literal),\n"
        "  blankExit: smoothStreamingText(blankExit),\n"
        "  quoteBlankExit: smoothStreamingText(quoteBlankExit),\n"
        "}));"
    )
    assert out["literal"] == (
        "```markdown\n- item\n- ```\nstill code\n```\n\n"
        "Explanation 1.\n\nExplanation 2."
    )
    assert out["blankExit"] == "- ```js\n  foo\n\nbar"
    assert out["quoteBlankExit"] == "> - ```js\n>   foo\n>\n> bar"


def test_settling_one_task_keeps_remaining_active_specialist_label() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const labels = [];\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r, l) => labels.push(r ? l : 'idle'),\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'step', task_id: 'a', specialist: 'coder', payload: { step: 1 },\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'step', task_id: 'b', specialist: 'doc_research',\n"
        "  payload: { step: 1 },\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'final', task_id: 'b', payload: { text: 'done b' },\n"
        "});\n"
        "process.stdout.write(JSON.stringify({ last: labels[labels.length - 1] }));"
    )
    assert out["last"] in ("coder · running", "doc_research · running")
    assert out["last"] != "main · running"


def test_set_running_ui_skips_unchanged_text_writes() -> None:
    out = _run_node(
        f"import {{ setRunningUi }} from '{_STATIC}controls.js';\n"
        "const state = fakeDoc.getElementById('runState');\n"
        "state.textContent = 'main · running';\n"
        "let writes = 0;\n"
        "let cur = state.textContent;\n"
        "Object.defineProperty(state, 'textContent', {\n"
        "  get: () => cur,\n"
        "  set: (v) => { writes++; cur = v; },\n"
        "});\n"
        "for (let i = 0; i < 50; i++) {\n"
        "  setRunningUi(fakeDoc, true, 'main · running');\n"
        "}\n"
        "process.stdout.write(JSON.stringify({ writes }));"
    )
    assert out["writes"] == 0


def test_smooth_stream_type7_after_break_setext_and_indented_code() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const tail = '<span>\\n```\\nliteral\\n</span>\\n\\nAfter';\n"
        "const brk = '---\\n' + tail;\n"
        "const setext = 'Title\\n===\\n' + tail;\n"
        "const ind = '    code\\n' + tail;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  brk: smoothStreamingText(brk),\n"
        "  setext: smoothStreamingText(setext),\n"
        "  ind: smoothStreamingText(ind),\n"
        "}));"
    )
    tail = "<span>\n```\nliteral\n</span>\n\nAfter"
    assert out["brk"] == "---\n" + tail
    assert out["setext"] == "Title\n===\n" + tail
    assert out["ind"] == "    code\n" + tail


def test_smooth_stream_list_fence_exits_on_nonblank_dedent() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const a = '- ```js\\nconst a = 1;';\n"
        "const b = '10. ```js\\ncode';\n"
        "const c = '- item\\n\\n  ```js\\n  foo\\n\\nbar';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  a: smoothStreamingText(a),\n"
        "  b: smoothStreamingText(b),\n"
        "  c: smoothStreamingText(c),\n"
        "}));"
    )
    assert out["a"] == "- ```js\nconst a = 1;"
    assert out["b"] == "10. ```js\ncode"
    assert out["c"] == "- item\n\n  ```js\n  foo\n\nbar"


def test_replay_places_queued_turn_before_terminal_system_note() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyHistory(\n"
        "  [{ task_id: 't1', prompt: 'queued prompt', status: 'stopped' }],\n"
        "  [{\n"
        "    kind: 'state_sync', task_id: 't1', seq: 2,\n"
        "    payload: { state: 'stopped', source: 'web' },\n"
        "  }],\n"
        ");\n"
        "process.stdout.write(JSON.stringify(\n"
        "  feed.inner.children.map((el) => el.className)));"
    )
    assert out == ["turn", "sys-line"]


def test_history_before_post_does_not_duplicate_or_resurrect_prompt() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ setRunningUi }} from '{_STATIC}controls.js';\n"
        f"import {{ createComposerHooks }} from '{_STATIC}wiring.js';\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r, l) => setRunningUi(fakeDoc, r, l),\n"
        "});\n"
        "feed.applyHistory(\n"
        "  [{ task_id: 't1', prompt: 'hi', status: 'done' }],\n"
        "  [{ kind: 'final', task_id: 't1', seq: 1, payload: { text: 'done!' } }],\n"
        ");\n"
        "const app = {\n"
        "  feed, nav: { curThread: 'web:t' },\n"
        "  composer: { specialist: 'main', workspace: '' }, doc: fakeDoc,\n"
        "  setMobilePage: () => {}, applyTheme: () => {}, slashDefs: [],\n"
        "  palette: { close: () => {}, updateSlash: () => {} },\n"
        "};\n"
        "createComposerHooks(app).onSent('hi', false, 't1');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  lines: feed.turns.get('t1').root.querySelectorAll('.user-line').length,\n"
        "  active: [...feed.activeTasks],\n"
        "  stopHidden: fakeDoc.getElementById('stopBtn').classList.contains('hidden'),\n"
        "}));"
    )
    assert out["lines"] == 1
    assert out["active"] == []
    assert out["stopHidden"] is True


def test_switching_to_longer_thread_resets_scroll_offset() -> None:
    out = _run_node(
        f"import {{ SmartScrollController }} from '{_STATIC}smart_scroll.js';\n"
        "const el = new FakeEl();\n"
        "el.clientHeight = 600;\n"
        "el.scrollHeight = 10000;\n"
        "let top = 0;\n"
        "Object.defineProperty(el, 'scrollTop', {\n"
        "  get: () => top,\n"
        "  set: (v) => {\n"
        "    top = Math.max(0, Math.min(v, el.scrollHeight - el.clientHeight));\n"
        "  },\n"
        "});\n"
        "const sc = new SmartScrollController(fakeDoc, el);\n"
        "sc.scrollToBottom();\n"
        "sc.reset();\n"
        "const resetTop = el.scrollTop;\n"
        "el.scrollHeight = 20000;\n"
        "sc.follow();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  resetTop, top: el.scrollTop, pinned: sc.pinned,\n"
        "}));"
    )
    assert out["resetTop"] == 0
    assert out["top"] == 19400
    assert out["pinned"] is True


def test_smooth_stream_lazy_list_continuation_and_quote_html_exit() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const lazy = '- item\\nlazy\\n  ```\\n---';\n"
        "const qExit = '> <div>\\n```sh\\n\\necho hello |';\n"
        "const qStay = '> <div>\\n> ```\\n> literal\\n> </div>\\n\\nAfter';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  lazy: smoothStreamingText(lazy),\n"
        "  qExit: smoothStreamingText(qExit),\n"
        "  qStay: smoothStreamingText(qStay),\n"
        "}));"
    )
    assert out["lazy"] == "- item\nlazy\n  ```\n---"
    assert out["qExit"] == "> <div>\n```sh\n\necho hello |\n```"
    assert out["qStay"] == "> <div>\n> ```\n> literal\n> </div>\n\nAfter"


def test_smooth_stream_resets_stale_list_indent_on_shallower_blocks() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const fence = '- item\\n\\n```python\\n  x = 1\\n\\n| not_a_table |';\n"
        "const pre = '- item\\n\\n<pre>\\n  indented\\ncol0\\n```js\\nstill pre';\n"
        "const outer = '- outer\\n  - inner\\n\\n  ```python\\n  x = 1\\n\\n  | a | b |';\n"
        "const quoteList = '- > ```js\\n  > - literal code line';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  fence: smoothStreamingText(fence),\n"
        "  pre: smoothStreamingText(pre),\n"
        "  outer: smoothStreamingText(outer),\n"
        "  quoteList: smoothStreamingText(quoteList),\n"
        "}));"
    )
    assert out["fence"] == (
        "- item\n\n```python\n  x = 1\n\n| not_a_table |\n```"
    )
    assert out["pre"] == (
        "- item\n\n<pre>\n  indented\ncol0\n```js\nstill pre"
    )
    assert out["outer"] == (
        "- outer\n  - inner\n\n  ```python\n  x = 1\n\n  | a | b |\n  ```"
    )
    assert out["quoteList"] == "- > ```js\n  > - literal code line\n  > ```"


def test_smooth_stream_dedent_fence_and_quote_list_html_exit() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const dedent = '  - item\\n  ```js\\n  code\\n```\\nafter';\n"
        "const pre = '  - item\\n  <pre>\\n```\\nnot a fence\\n</pre>\\n\\nreal para';\n"
        "const qComment = '> - foo\\n>   <!--\\n> bar\\n> ```js\\n' +\n"
        "  '> const x = a --> b;\\n> ```\\n> Done!';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  dedent: smoothStreamingText(dedent),\n"
        "  pre: smoothStreamingText(pre),\n"
        "  qComment: smoothStreamingText(qComment),\n"
        "}));"
    )
    assert out["dedent"] == "  - item\n  ```js\n  code\n```\nafter"
    assert out["pre"] == (
        "  - item\n  <pre>\n```\nnot a fence\n</pre>\n\nreal para"
    )
    assert out["qComment"] == (
        "> - foo\n>   <!--\n> bar\n> ```js\n> const x = a --> b;\n> ```\n> Done!"
    )


def test_smooth_stream_unquoted_blocks_exit_quote_list_indent() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const pre = '> - item\\n  <pre>\\n```js\\nraw\\n</pre>\\n\\nAfter';\n"
        "const fence = '> - item\\n  ```js\\nfoo\\n```\\n\\nAfter';\n"
        "const div = '> - item\\n  <div>\\n```js\\n\\nAfter';\n"
        "const lazy = '> - item\\nlazy\\n  <pre>\\n```js\\nraw\\n</pre>';\n"
        "const blank = '> - item\\n\\n  <pre>\\n```js\\nraw\\n</pre>';\n"
        "const span = '> - item\\n  <span>\\n```js\\nfoo';\n"
        "const ordered = '> 1. item\\n   <pre>\\n```js\\nraw\\n</pre>';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  pre, fence, div, lazy, blank, span, ordered,\n"
        "  got: [pre, fence, div, lazy, blank, span, ordered]\n"
        "    .map((s) => smoothStreamingText(s)),\n"
        "}));"
    )
    expected = [
        out["pre"],
        out["fence"],
        out["div"],
        out["lazy"],
        out["blank"],
        out["span"] + "\n```",
        out["ordered"],
    ]
    assert out["got"] == expected


def test_smooth_stream_dedented_fence_exits_list_to_top_level() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const wide = '1. one\\n    ```\\n  ```\\n# code\\nalert(1)';\n"
        "const nested = '- outer\\n  - inner\\n\\n  ```py\\n  x = 1\\nafter';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  wide: smoothStreamingText(wide),\n"
        "  nested: smoothStreamingText(nested),\n"
        "}));"
    )
    assert out["wide"] == "1. one\n    ```\n  ```\n# code\nalert(1)\n  ```"
    assert out["nested"] == "- outer\n  - inner\n\n  ```py\n  x = 1\nafter"


def test_smooth_stream_quote_depth_scopes_list_and_paragraph() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const inner = '> > - item\\n>   ```js\\n> # code';\n"
        "const unindented = '- item\\n> > qq\\n  ```\\n```';\n"
        "const quoteCode = '- item\\n>     code\\n<span>\\n```js';\n"
        "const listQuoteCode = '- item\\n  >     code\\n<span>\\n```js';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  inner: smoothStreamingText(inner),\n"
        "  unindented: smoothStreamingText(unindented),\n"
        "  quoteCode: smoothStreamingText(quoteCode),\n"
        "  listQuoteCode: smoothStreamingText(listQuoteCode),\n"
        "}));"
    )
    assert out["inner"] == "> > - item\n>   ```js\n> # code\n>   ```"
    assert out["unindented"] == "- item\n> > qq\n  ```\n```"
    assert out["quoteCode"] == "- item\n>     code\n<span>\n```js"
    assert out["listQuoteCode"] == (
        "- item\n  >     code\n<span>\n```js"
    )


def test_smooth_stream_tab_list_sibling_and_nested_quote_spacing() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const tab = '-\\tfoo\\n    ```js\\n    code\\n    ```\\n\\nafter';\n"
        "const sibling = '- a\\n1. b\\n  ```js\\nx = 1\\n  ```\\nafter';\n"
        "const qSpace = '>   > ```js\\n> > code\\n> > ```\\n> > after';\n"
        "const qPre = '>   > <pre>\\n> > ```\\n> > raw\\n> > </pre>\\n\\ndone';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  cases: [tab, sibling, qSpace, qPre],\n"
        "  got: [tab, sibling, qSpace, qPre].map((s) => smoothStreamingText(s)),\n"
        "}));"
    )
    assert out["got"] == out["cases"]


def test_smooth_stream_quote_tab_stop_and_wide_list_blockquote() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const qTab = '> - item\\n>   ```js\\n>   code\\n>\\t```\\n>\\tafter';\n"
        "const wideQ = '10. item\\n\\n    > ```js\\n    > code';\n"
        "const wideClosed = wideQ + '\\n    > ```\\n    > done';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  qTab: smoothStreamingText(qTab),\n"
        "  wideQ: smoothStreamingText(wideQ),\n"
        "  wideClosed: smoothStreamingText(wideClosed),\n"
        "}));"
    )
    assert out["qTab"] == "> - item\n>   ```js\n>   code\n>\t```\n>\tafter"
    assert out["wideQ"] == "10. item\n\n    > ```js\n    > code\n    > ```"
    assert out["wideClosed"] == (
        "10. item\n\n    > ```js\n    > code\n    > ```\n    > done"
    )


def test_smooth_stream_quote_base_indent_and_space_before_tab() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const dedent = '  > ```py\\n> > ```js\\n> code';\n"
        "const overTop = '> quote\\n  > ```js\\n    > # head';\n"
        "const overWide = '10. item\\n\\n      > ```py\\n        > code';\n"
        "const spaceTab = '> \\t```py\\n> > ```js';\n"
        "const twoSpaceTab = '>  \\t```py\\n> > ```js';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  dedent: smoothStreamingText(dedent),\n"
        "  overTop: smoothStreamingText(overTop),\n"
        "  overWide: smoothStreamingText(overWide),\n"
        "  spaceTab: smoothStreamingText(spaceTab),\n"
        "  twoSpaceTab: smoothStreamingText(twoSpaceTab),\n"
        "}));"
    )
    assert out["dedent"] == "  > ```py\n> > ```js\n> code\n  > ```"
    assert out["overTop"] == "> quote\n  > ```js\n    > # head"
    assert out["overWide"] == "10. item\n\n      > ```py\n        > code"
    assert out["spaceTab"] == "> \t```py\n> > ```js\n>   ```"
    assert out["twoSpaceTab"] == ">  \t```py\n> > ```js\n>   ```"


def test_smooth_stream_tab_closing_fence_and_nested_quote_gap() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const listTab = '- item\\n  ```js\\n  code\\n  \\t```\\n  after';\n"
        "const qTab = '> - item\\n>   ```js\\n>   code\\n>   \\t```\\n>   after';\n"
        "const gap = '> > ```js\\n> > code\\n>    > more\\n> > ```\\n> > after';\n"
        "const listGap = '- > > ```js\\n  > > code\\n' +\n"
        "  '  >    > more\\n  > > ```\\n  > > after';\n"
        "const bareTab = '- item\\n  ```js\\n  code\\n\\t```\\n  after';\n"
        "const ordTab = '1. item\\n   ```js\\n   code\\n  \\t```\\n   after';\n"
        "const nestedTab = '>> ```js\\n>> code\\n>> \\t```\\n>> tail';\n"
        "const deepTab = '>    > ```js\\n>    > code\\n>    > \\t```\\n>    > tail';\n"
        "const cases = [\n"
        "  listTab, qTab, gap, listGap, bareTab, ordTab, nestedTab, deepTab,\n"
        "];\n"
        "process.stdout.write(JSON.stringify({\n"
        "  cases, got: cases.map((s) => smoothStreamingText(s)),\n"
        "}));"
    )
    assert out["got"] == out["cases"]


def test_smooth_stream_tab_list_blocks_and_tabs_between_quotes() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const fence = '- item\\n\\t```js\\n\\tcode\\n\\t```\\n\\tafter';\n"
        "const html = '- item\\n\\t<div>\\n\\t```js\\n\\t```\\n\\t</div>\\n\\nend';\n"
        "const openFence = '- item\\n\\t```js\\n\\tcode';\n"
        "const qChain = '>\\t>```js\\n>\\t>code\\n>\\t> \\t```\\n>\\t> \\tafter';\n"
        "const cases = [fence, html, qChain];\n"
        "process.stdout.write(JSON.stringify({\n"
        "  cases, got: cases.map((s) => smoothStreamingText(s)),\n"
        "  openFence: smoothStreamingText(openFence),\n"
        "}));"
    )
    assert out["got"] == out["cases"]
    assert out["openFence"] == "- item\n\t```js\n\tcode\n    ```"


def test_smooth_stream_top_quote_tab_ignores_stale_list_indent() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const afterList = '- item\\n> \\t```js\\n> \\tcode\\n> ```\\n> after';\n"
        "const deeper = '> - item\\n>> \\t```js\\n>> \\tcode\\n>> ```\\n>> after';\n"
        "const cases = [afterList, deeper];\n"
        "process.stdout.write(JSON.stringify({\n"
        "  cases, got: cases.map((s) => smoothStreamingText(s)),\n"
        "}));"
    )
    assert out["got"] == out["cases"]


def test_htm_and_xhtml_fences_highlight_as_xml() -> None:
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        "const html = ['htm', 'xhtml'].map((lang) =>\n"
        "  renderMarkdown.blocks('```' + lang + '\\n<b>hi</b>\\n```')[0].html\n"
        ").join('\\n');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  plainCount: (html.match(/data-lang=\"plaintext\"/g) || []).length,\n"
        "  xmlCount: (html.match(/data-lang=\"xml\"/g) || []).length,\n"
        "  previews: (html.match(/data-code-preview/g) || []).length,\n"
        "}));"
    )
    assert out["plainCount"] == 0
    assert out["xmlCount"] == 2
    assert out["previews"] == 2


def test_smooth_stream_shallower_list_pops_quoted_list_and_tab_closer() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        "const sibling = '> - a\\n1. b\\n```\\ncode\\n```\\n\\npara';\n"
        "const lazyTab = '> - item\\nlazy\\n> \\t```\\n> \\tcode';\n"
        "const smoothed = smoothStreamingText(lazyTab);\n"
        "const html = renderMarkdown.blocks(smoothed).map((b) => b.html).join('');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  sibling: smoothStreamingText(sibling), smoothed,\n"
        "  codeCount: (html.match(/class=\"code-block\"/g) || []).length,\n"
        "  hasLiteralFence: html.includes('code  ```'),\n"
        "}));"
    )
    assert out["sibling"] == "> - a\n1. b\n```\ncode\n```\n\npara"
    assert out["codeCount"] == 1
    assert out["hasLiteralFence"] is False


def test_smooth_stream_quoted_list_marker_and_para_list_rules() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const qMarker = '- item\\n> - quoted\\n  ```js\\n' +\n"
        "  'const x = 1;\\n  ```\\n\\nDone.';\n"
        "const ordered = 'First line\\n2. second\\n    ```js\\n    const x = 1;\\n    ```';\n"
        "const emptyMark = 'para\\n* \\n    ```js\\n    code';\n"
        "const cases = [qMarker, ordered, emptyMark];\n"
        "process.stdout.write(JSON.stringify({\n"
        "  cases, got: cases.map((s) => smoothStreamingText(s)),\n"
        "}));"
    )
    assert out["got"] == out["cases"]


def test_smooth_stream_sibling_ordered_fence_and_wide_list_padding() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const sibling = '1. First\\n2. ```js\\ncode';\n"
        "const paraTicks = 'foo\\n2. ```js\\nbar';\n"
        "const wideOrd = '1. bar\\n2.     ```js';\n"
        "const wideBul = '-     ```js';\n"
        "const cases = [sibling, paraTicks, wideOrd, wideBul];\n"
        "process.stdout.write(JSON.stringify({\n"
        "  cases, got: cases.map((s) => smoothStreamingText(s)),\n"
        "}));"
    )
    assert out["got"] == out["cases"]


def test_smooth_stream_wide_list_dedent_stays_indented_code() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const wideBullet = '   - item\\n\\n    ```js\\n    code';\n"
        "const wideOrdered = '   1.     wide\\n    ```js\\n\\n# AFTER';\n"
        "const cases = [wideBullet, wideOrdered];\n"
        "process.stdout.write(JSON.stringify({\n"
        "  cases, got: cases.map((s) => smoothStreamingText(s)),\n"
        "}));"
    )
    assert out["got"] == out["cases"]


def test_smooth_stream_nested_quote_fence_under_quoted_list() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const nested = '> - item\\n>   > ```js\\n>   > code\\n>   > ```\\n>   > end';\n"
        "const deep = '> - item\\n>   > > ```js\\n>   > > code\\n>   > > ```';\n"
        "const cases = [nested, deep];\n"
        "process.stdout.write(JSON.stringify({\n"
        "  cases, got: cases.map((s) => smoothStreamingText(s)),\n"
        "}));"
    )
    assert out["got"] == out["cases"]


def test_code_copy_resets_failed_label_and_cancels_stale_timer() -> None:
    out = _run_node(
        f"import {{ CodePreviewController }} from '{_STATIC}code_preview.js';\n"
        "const timers = new Map();\n"
        "let nextId = 1;\n"
        "globalThis.setTimeout = (fn) => {\n"
        "  const id = nextId++; timers.set(id, fn); return id;\n"
        "};\n"
        "globalThis.clearTimeout = (id) => { timers.delete(id); };\n"
        "const ctl = new CodePreviewController(fakeDoc, new FakeEl(), {\n"
        "  clipboard: null,\n"
        "});\n"
        "ctl.fallbackCopy = () => false;\n"
        "const btn = new FakeEl('button');\n"
        "await ctl.copy(btn, 'x');\n"
        "const failedLabel = btn.textContent;\n"
        "for (const fn of [...timers.values()]) { fn(); }\n"
        "timers.clear();\n"
        "const failedReset = btn.textContent;\n"
        "ctl.fallbackCopy = () => true;\n"
        "await ctl.copy(btn, 'x');\n"
        "const copiedLabel = btn.textContent;\n"
        "await ctl.copy(btn, 'x');\n"
        "const pendingBeforeReset = timers.size;\n"
        "for (const fn of [...timers.values()]) { fn(); }\n"
        "process.stdout.write(JSON.stringify({\n"
        "  failedLabel, failedReset, copiedLabel, pendingBeforeReset,\n"
        "  resetLabel: btn.textContent,\n"
        "}));"
    )
    assert out["failedLabel"] == "失败"
    assert out["failedReset"] == "复制"
    assert out["copiedLabel"] == "已复制"
    assert out["pendingBeforeReset"] == 1
    assert out["resetLabel"] == "复制"


def test_stream_preserves_pipe_lines_inside_code_fence() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "process.stdout.write(JSON.stringify(\n"
        "  smoothStreamingText('```python\\n\\nflags = a |')));"
    )
    assert out == "```python\n\nflags = a |\n```"


def test_decision_and_final_not_overwritten_by_pending_delta_frame() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const rafs = mockAnimationFrames();\n"
        "const feed = makeFeedView(FeedView);\n"
        "const emit = (kind, task_id, payload) => feed.applyEvent({\n"
        "  kind, task_id, specialist: 'main', payload, seq: 1,\n"
        "});\n"
        "emit('text_delta', 'a', { delta: 'partial draft' });\n"
        "emit('need_decision', 'a', { approval_id: 'ap1', text: 'approve wiki?' });\n"
        "emit('text_delta', 'b', { delta: 'report partial' });\n"
        "emit('final', 'b', { text: 'final peer report' });\n"
        "for (const fn of rafs.values()) { fn(); }\n"
        "process.stdout.write(JSON.stringify({\n"
        "  bodyA: feed.turns.get('a').body?.innerHTML || '',\n"
        "  bodyB: feed.turns.get('b').body?.innerHTML || '',\n"
        "}));"
    )
    assert "approve wiki?" in out["bodyA"]
    assert "partial draft" not in out["bodyA"]
    assert "final peer report" in out["bodyB"]
    assert "report partial" not in out["bodyB"]


def test_approve_decision_keeps_running_until_resumed_final() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const states = [];\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r) => states.push(r ? 'run' : 'idle'),\n"
        "}, fakeDoc.getElementById('feed'));\n"
        "const emit = (kind, payload) => feed.applyEvent({\n"
        "  kind, task_id: 'a', specialist: 'main', payload, seq: 1,\n"
        "});\n"
        "emit('need_decision', { approval_id: 'ap1', text: 'ok?' });\n"
        "emit('state_sync', { state: 'decided', decision: 'approve' });\n"
        "const activeAfterApprove = feed.activeTasks.has('a');\n"
        "const stopVisible = !fakeDoc.getElementById('stopBtn')\n"
        "  .classList.contains('hidden');\n"
        "emit('final', { text: 'resumed done' });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  activeAfterApprove, stopVisible, lastState: states[states.length - 1],\n"
        "}));"
    )
    assert out["activeAfterApprove"] is True
    assert out["stopVisible"] is True
    assert out["lastState"] == "idle"


def test_stop_without_delta_and_thread_archive_skip_empty_bubble() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: '', seq: 1,\n"
        "  payload: { state: 'archived', source: 'web' },\n"
        "});\n"
        "const emptyTurns = feed.turns.size;\n"
        "feed.appendUserMessage('run tool', 'a');\n"
        "feed.applyEvent({\n"
        "  kind: 'step', task_id: 'a', seq: 2,\n"
        "  payload: { step: 1, channel: 'tool_call', name: 'bash' },\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: 'a', seq: 3,\n"
        "  payload: { state: 'stopped', source: 'web' },\n"
        "});\n"
        "process.stdout.write(JSON.stringify({\n"
        "  emptyTurns, hasBody: Boolean(feed.turns.get('a').body),\n"
        "}));"
    )
    assert out["emptyTurns"] == 0
    assert out["hasBody"] is False


def test_stream_sync_preserves_open_details_on_replace() -> None:
    out = _run_node(
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        "const host = new FakeEl();\n"
        "const render = { blocks: () => [{ key: 'k', html: '' }] };\n"
        "const view = new MarkdownStreamView(fakeDoc, host, { render });\n"
        "view.update('step 1');\n"
        "const prevDetails = new FakeEl('details');\n"
        "prevDetails.open = true;\n"
        "view.slots[0].el.appendChild(prevDetails);\n"
        "const origCreate = fakeDoc.createElement;\n"
        "fakeDoc.createElement = (tag) => {\n"
        "  const el = origCreate(tag);\n"
        "  Object.defineProperty(el, 'innerHTML', {\n"
        "    set: (v) => { el._innerHTML = v; el.children = [new FakeEl('details')]; },\n"
        "    get: () => el._innerHTML,\n"
        "  });\n"
        "  return el;\n"
        "};\n"
        "render.blocks = () => [{ key: 'k2', html: '<details></details>' }];\n"
        "view.update('step 1\\nstep 2');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  keptOpen: host.children[0].children[0].open === true,\n"
        "}));"
    )
    assert out["keptOpen"] is True


def test_error_banner_lands_below_unflushed_stream_body() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const rafs = mockAnimationFrames();\n"
        "const feed = makeFeedView(FeedView);\n"
        "const emit = (kind, payload) => feed.applyEvent({\n"
        "  kind, task_id: 'a', specialist: 'main', payload, seq: 1,\n"
        "});\n"
        "emit('text_delta', { delta: 'partial answer' });\n"
        "emit('error', { error: 'boom' });\n"
        "for (const fn of rafs.values()) { fn(); }\n"
        "process.stdout.write(JSON.stringify(\n"
        "  feed.turns.get('a').slot.children.map((el) => el.className)));"
    )
    assert out == ["agent-head", "agent-body", "err-box"]


def test_approval_resume_preserves_phase_one_and_separates_phase_two() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "const emit = (kind, seq, payload) => feed.applyEvent({\n"
        "  kind, task_id: 't1', seq, payload,\n"
        "});\n"
        "const q = 'I need approval to write to the wiki. Proceed?';\n"
        "emit('need_decision', 1, { approval_id: 't1', text: q });\n"
        "emit('state_sync', 2, { state: 'decided', decision: 'approve' });\n"
        "emit('text_delta', 3, { delta: 'Wiki updated **successfully**.' });\n"
        "const during = feed.turns.get('t1').body.innerHTML;\n"
        "emit('final', 4, { text: 'Wiki updated **successfully**.' });\n"
        "const after = feed.turns.get('t1').body.innerHTML;\n"
        "process.stdout.write(JSON.stringify({ during, after }));"
    )
    for html in (out["during"], out["after"]):
        assert "I need approval to write to the wiki. Proceed?" in html
        assert "<strong>successfully</strong>" in html
        assert "Proceed?Wiki" not in html


def test_thread_archive_keeps_running_task_active() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.appendUserMessage('long task', 't1');\n"
        "feed.applyEvent({\n"
        "  kind: 'step', task_id: 't1', seq: 1, payload: { step: 1 },\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: '', seq: 2,\n"
        "  payload: { state: 'archived', source: 'web' },\n"
        "});\n"
        "const afterArchive = {\n"
        "  active: feed.activeTasks.has('t1'),\n"
        "  terminal: feed.turns.get('t1').terminal,\n"
        "};\n"
        "feed.applyEvent({\n"
        "  kind: 'step', task_id: 't1', seq: 3, payload: { step: 2 },\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'text_delta', task_id: 't1', seq: 4, payload: { delta: 'ok' },\n"
        "});\n"
        "process.stdout.write(JSON.stringify({\n"
        "  afterArchive, steps: feed.turns.get('t1').steps.byNum.size,\n"
        "  raw: feed.turns.get('t1')._rawText,\n"
        "}));"
    )
    assert out["afterArchive"] == {"active": True, "terminal": False}
    assert out["steps"] == 2
    assert out["raw"] == "ok"


def test_trailing_deltas_and_steps_after_stop_do_not_resurrect_task() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const states = [];\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r) => states.push(r ? 'run' : 'idle'),\n"
        "});\n"
        "const emit = (kind, seq, payload) => feed.applyEvent({\n"
        "  kind, task_id: 'a', specialist: 'main', seq, payload,\n"
        "});\n"
        "emit('step', 1, { step: 1, status: 'running' });\n"
        "emit('text_delta', 2, { delta: 'part 1 ' });\n"
        "emit('state_sync', 3, { state: 'stopped', source: 'web' });\n"
        "emit('text_delta', 4, { delta: '| a | b |' });\n"
        "emit('step', 5, { step: 2, status: 'running' });\n"
        "emit('text_delta', 5.5, { delta: '\\n|---|---|\\n| 1 | 2 |' });\n"
        "emit('final', 6, { text: 'authoritative' });\n"
        "emit('text_delta', 7, { delta: 'STALE' });\n"
        "const view = feed.turns.get('a');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  active: [...feed.activeTasks], lastState: states[states.length - 1],\n"
        "  stepsSettled: view.steps.settled, raw: view._rawText,\n"
        "  body: view.body?.innerHTML || '',\n"
        "}));"
    )
    assert out["active"] == []
    assert out["lastState"] == "idle"
    assert out["stepsSettled"] is True
    assert out["raw"] == "authoritative"
    assert "STALE" not in out["body"]


def test_late_delta_after_empty_error_keeps_body_above_error_box() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "const emit = (kind, seq, payload) => feed.applyEvent({\n"
        "  kind, task_id: 'a', seq, payload,\n"
        "});\n"
        "emit('error', 1, { error: 'boom' });\n"
        "emit('text_delta', 2, { delta: 'flushed tail' });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  order: feed.turns.get('a').slot.children.map((el) => el.className),\n"
        "  active: feed.activeTasks.size,\n"
        "}));"
    )
    assert out["order"] == ["agent-head", "agent-body", "err-box"]
    assert out["active"] == 0


def test_history_replay_suppresses_live_hooks_and_syncs_once() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const calls = { settled: 0, prompt: 0, running: 0, approval: 0 };\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onUserPrompt: () => { calls.prompt++; },\n"
        "  onRunning: () => { calls.running++; },\n"
        "  onApproval: () => { calls.approval++; },\n"
        "  onSettled: () => { calls.settled++; },\n"
        "});\n"
        "calls.running = 0; calls.approval = 0;\n"
        "const turns = [];\n"
        "const events = [];\n"
        "for (let i = 0; i < 20; i++) {\n"
        "  const id = 't' + i;\n"
        "  turns.push({ task_id: id, prompt: 'p' + i, status: 'done' });\n"
        "  events.push({\n"
        "    kind: 'state_sync', task_id: id, seq: i * 2,\n"
        "    payload: { state: 'steered', text: 'steer ' + i },\n"
        "  });\n"
        "  events.push({\n"
        "    kind: 'final', task_id: id, seq: i * 2 + 1, payload: { text: 'ok' },\n"
        "  });\n"
        "}\n"
        "feed.applyHistory(turns, events);\n"
        "const afterReplay = { ...calls, turns: feed.turns.size };\n"
        "feed.applyEvent({\n"
        "  kind: 'final', task_id: 'live', seq: 99, payload: { text: 'live' },\n"
        "});\n"
        "process.stdout.write(JSON.stringify({ afterReplay, calls }));"
    )
    assert out["afterReplay"]["settled"] == 0
    assert out["afterReplay"]["prompt"] == 0
    assert out["afterReplay"]["running"] <= 1
    assert out["afterReplay"]["turns"] == 20
    assert out["calls"]["settled"] == 1


def test_steer_echo_then_final_before_post_dedupes() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.appendUserMessage('parent', 'a');\n"
        "feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: 'a', seq: 2,\n"
        "  payload: { state: 'steered', text: 'also do X' },\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'final', task_id: 'a', seq: 3, payload: { text: 'done' },\n"
        "});\n"
        "feed.appendUserMessage('also do X', 'a', { isSteer: true });\n"
        "const view = feed.turns.get('a');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  lines: view.root.querySelectorAll('.user-line').length,\n"
        "  balance: view.steerBalance.size,\n"
        "}));"
    )
    assert out["lines"] == 2
    assert out["balance"] == 0


def test_early_steer_echo_before_post_response_dedupes() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.appendUserMessage('parent', 'a');\n"
        "const echo = (seq) => feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: 'a', seq,\n"
        "  payload: { state: 'steered', text: '继续' },\n"
        "});\n"
        "echo(2);\n"
        "feed.appendUserMessage('继续', 'a', { isSteer: true });\n"
        "feed.appendUserMessage('继续', 'a', { isSteer: true });\n"
        "echo(3);\n"
        "const view = feed.turns.get('a');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  lines: view.root.querySelectorAll('.user-line').length,\n"
        "  pending: view.steerBalance.size,\n"
        "}));"
    )
    assert out["lines"] == 3
    assert out["pending"] == 0


def test_stream_sync_preserves_collapsed_open_details() -> None:
    out = _run_node(
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        "const host = new FakeEl();\n"
        "const render = { blocks: () => [{ key: 'k', html: '' }] };\n"
        "const view = new MarkdownStreamView(fakeDoc, host, { render });\n"
        "const origCreate = fakeDoc.createElement;\n"
        "fakeDoc.createElement = (tag) => {\n"
        "  const el = origCreate(tag);\n"
        "  Object.defineProperty(el, 'innerHTML', {\n"
        "    set: (v) => {\n"
        "      el._innerHTML = v;\n"
        "      const d = new FakeEl('details'); d.open = true;\n"
        "      el.children = [d];\n"
        "    },\n"
        "    get: () => el._innerHTML,\n"
        "  });\n"
        "  return el;\n"
        "};\n"
        "view.update('line 1');\n"
        "view.slots[0].el.children[0].open = false;\n"
        "render.blocks = () => [{ key: 'k2', html: '' }];\n"
        "view.update('line 1\\nline 2');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  keptClosed: host.children[0].children[0].open === false,\n"
        "}));"
    )
    assert out["keptClosed"] is True


def test_background_system_note_respects_unpinned_scroll_position() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feedEl = new FakeEl();\n"
        "const feed = makeFeedView(FeedView, {}, feedEl);\n"
        "feedEl.scrollHeight = 1000;\n"
        "feedEl.clientHeight = 400;\n"
        "feedEl.scrollTop = 100;\n"
        "feedEl.listeners.scroll();\n"
        "feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: 'c1', seq: 1,\n"
        "  payload: { state: 'settled', source: 'system' },\n"
        "});\n"
        "const afterSys = {\n"
        "  top: feedEl.scrollTop, pinned: feed.scroller.pinned,\n"
        "  pill: !feed.scroller.pill.className.includes('hidden'),\n"
        "};\n"
        "feed.appendUserMessage('mine', 't1');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  afterSys, afterOwn: feedEl.scrollTop, pinned: feed.scroller.pinned,\n"
        "}));"
    )
    assert out["afterSys"] == {"top": 100, "pinned": False, "pill": True}
    assert out["afterOwn"] == 1000
    assert out["pinned"] is True


def test_replayed_child_turn_uses_event_created_at_timestamp() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "const created = '2026-11-01T01:01:00Z';\n"
        "const expected = new Date(created).toLocaleTimeString(\n"
        "  'zh-CN', { hour12: false });\n"
        "feed.applyEvent({\n"
        "  kind: 'final', task_id: 'c1', specialist: 'coder', seq: 1,\n"
        "  created_at: created, payload: { text: 'child done' },\n"
        "});\n"
        "const when = feed.turns.get('c1').head.children[1].textContent;\n"
        "process.stdout.write(JSON.stringify({ when, expected }));"
    )
    assert out["when"] == out["expected"]


def test_prompt_sent_before_history_is_not_duplicated_on_load() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.appendUserMessage('hello', 't1');\n"
        "feed.loadTurns([{\n"
        "  task_id: 't1', specialist: 'main', prompt: 'hello', status: 'running',\n"
        "}]);\n"
        "process.stdout.write(JSON.stringify(\n"
        "  feed.turns.get('t1').root.querySelectorAll('.user-line').length));"
    )
    assert out == 1


def test_empty_final_finalizes_unflushed_stream_tail() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const rafs = mockAnimationFrames();\n"
        "const feed = makeFeedView(FeedView);\n"
        "const emit = (kind, payload) => feed.applyEvent({\n"
        "  kind, task_id: 'a', specialist: 'main', payload, seq: 1,\n"
        "});\n"
        "emit('text_delta', { delta: 'streamed **tail**' });\n"
        "emit('final', { text: '' });\n"
        "for (const fn of rafs.values()) { fn(); }\n"
        "process.stdout.write(JSON.stringify(\n"
        "  feed.turns.get('a').body?.innerHTML || ''));"
    )
    assert "<strong>tail</strong>" in out


def test_concurrent_running_state_stays_until_all_tasks_settle() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const states = [];\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r, l) => states.push(r ? 'run' : 'idle:' + l),\n"
        "});\n"
        "const emit = (kind, task_id, payload) => feed.applyEvent({\n"
        "  kind, task_id, specialist: 'main', payload, seq: 1,\n"
        "});\n"
        "emit('step', 'a', { step: 1, status: 'running' });\n"
        "emit('step', 'b', { step: 1, status: 'running' });\n"
        "emit('final', 'a', { text: 'done A' });\n"
        "const afterA = states[states.length - 1];\n"
        "emit('need_decision', 'b', { approval_id: 'ap1', text: 'ok?' });\n"
        "const bView = feed.turns.get('b');\n"
        "const decisionLabel = bView.steps.toggle.textContent;\n"
        "emit('state_sync', 'b', { state: 'decided', source: 'feishu' });\n"
        "emit('final', 'b', { text: 'done B' });\n"
        "process.stdout.write(JSON.stringify({ afterA, decisionLabel, states }));"
    )
    assert out["afterA"] == "run"
    assert "waiting" in out["decisionLabel"]
    assert out["states"][-1].startswith("idle")


def test_stop_and_error_flush_tail_and_keep_history_timestamps() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const rafs = mockAnimationFrames();\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.loadTurns([{\n"
        "  task_id: 'a', specialist: 'main',\n"
        "  created_at: '2026-12-01T04:00:00Z', prompt: 'hi',\n"
        "}]);\n"
        "const emit = (kind, task_id, payload) => feed.applyEvent({\n"
        "  kind, task_id, specialist: 'main', payload, seq: 1,\n"
        "});\n"
        "const partial = '结果如下\\n\\n| 指标 | 数值 |';\n"
        "emit('text_delta', 'a', { delta: partial });\n"
        "emit('state_sync', 'a', { state: 'stopped', source: 'web' });\n"
        "for (const fn of rafs.values()) { fn(); }\n"
        "emit('text_delta', 'b', { delta: partial });\n"
        "emit('error', 'b', { error: 'boom' });\n"
        "for (const fn of rafs.values()) { fn(); }\n"
        "const headTime = feed.turns.get('a').head?.children[1]?.textContent;\n"
        "const expectedTime = new Date('2026-12-01T04:00:00Z')\n"
        "  .toLocaleTimeString('zh-CN', { hour12: false });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  bodyA: feed.turns.get('a').body?.innerHTML || '',\n"
        "  bodyB: feed.turns.get('b').body?.innerHTML || '',\n"
        "  headTime, expectedTime,\n"
        "}));"
    )
    assert "指标" in out["bodyA"]
    assert "指标" in out["bodyB"]
    assert out["headTime"] == out["expectedTime"]


def test_anchor_click_stays_in_thread_and_settled_clears_running() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const states = [];\n"
        "const feedEl = new FakeEl();\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r) => states.push(r ? 'run' : 'idle'),\n"
        "}, feedEl);\n"
        "globalThis.location.hash = '#web%3Aseed';\n"
        "const link = new FakeEl('a');\n"
        "link.setAttribute('href', '#background');\n"
        "feedEl.appendChild(link);\n"
        "let prevented = false;\n"
        "feedEl.listeners.click({\n"
        "  target: link, preventDefault: () => { prevented = true; },\n"
        "});\n"
        "const emit = (kind, payload) => feed.applyEvent({\n"
        "  kind, task_id: 'child1', specialist: 'coder', payload, seq: 1,\n"
        "});\n"
        "emit('step', { step: 1, status: 'running' });\n"
        "emit('state_sync', { state: 'settled', source: 'system' });\n"
        "process.stdout.write(JSON.stringify({\n"
        "  prevented, hash: globalThis.location.hash,\n"
        "  active: feed.activeTasks.size, lastState: states[states.length - 1],\n"
        "}));"
    )
    assert out["prevented"] is True
    assert out["hash"] == "#web%3Aseed"
    assert out["active"] == 0
    assert out["lastState"] == "idle"


def test_history_replay_preserves_child_turn_chronology() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.loadTurns([\n"
        "  { task_id: 't1', specialist: 'main', prompt: 'p1', status: 'done' },\n"
        "  { task_id: 't2', specialist: 'main', prompt: 'p2', status: 'done' },\n"
        "]);\n"
        "const evs = [\n"
        "  { kind: 'final', task_id: 't1', seq: 2, payload: { text: 'r1' } },\n"
        "  { kind: 'step', task_id: 'c1', seq: 3, payload: { step: 1 } },\n"
        "  { kind: 'final', task_id: 't2', seq: 6, payload: { text: 'r2' } },\n"
        "];\n"
        "for (const ev of evs) { feed.applyEvent(ev); }\n"
        "const order = feed.inner.children.map((el) => el.dataset.taskId);\n"
        "process.stdout.write(JSON.stringify({ order }));"
    )
    assert out["order"] == ["t1", "c1", "t2"]


def test_stream_view_reuses_settled_dom_and_updates_changed_tail() -> None:
    out = _run_node(
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        f"import {{ loadLanguage }} from '{_STATIC}highlight.js';\n"
        "await loadLanguage('python');\n"
        "const host = new FakeEl();\n"
        "const view = new MarkdownStreamView(fakeDoc, host);\n"
        "view.update('# Title\\n\\nFirst para.\\n\\n```python\\ndef ', true);\n"
        "const titleEl = host.children[0];\n"
        "const paraEl = host.children[1];\n"
        "const midCodeHtml = host.children[2].innerHTML;\n"
        "view.update('# Title\\n\\nFirst para.\\n\\n```python\\ndef x():'\n"
        "  + '\\n  return 1\\n```\\n\\nSecond para.', true);\n"
        "const keptTitle = host.children[0] === titleEl;\n"
        "const keptPara = host.children[1] === paraEl;\n"
        "const codeChanged = host.children[2].innerHTML !== midCodeHtml;\n"
        "view.finish('# Title\\n\\nFirst para.\\n\\n```python\\ndef x():'\n"
        "  + '\\n  return 1\\n```\\n\\nSecond para.');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  keptTitle, keptPara, codeChanged, count: host.children.length,\n"
        "  midCodeHtml, finalHtml: host.innerHTML || host.children.map(\n"
        "    (c) => c.innerHTML).join(''),\n"
        "}));"
    )
    assert out["keptTitle"] is True
    assert out["keptPara"] is True
    assert out["codeChanged"] is True
    assert "hljs-keyword" in out["finalHtml"]
    assert out["count"] == 4
    assert "Second para." in out["finalHtml"]


def test_feed_view_flushes_concurrent_turn_deltas_after_peer_final() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const rafs = mockAnimationFrames();\n"
        "const feed = makeFeedView(FeedView);\n"
        "const emit = (kind, task_id, payload) => feed.applyEvent({\n"
        "  kind, task_id, specialist: 'main', payload, seq: 1,\n"
        "});\n"
        "emit('text_delta', 'a', { delta: 'alpha' });\n"
        "emit('text_delta', 'b', { delta: 'beta' });\n"
        "emit('final', 'a', { text: 'alpha final' });\n"
        "for (const fn of rafs.values()) { fn(); }\n"
        "const viewB = feed.turns.get('b');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  bodyA: feed.turns.get('a').body?.innerHTML || '',\n"
        "  bodyB: viewB.body?.innerHTML || '',\n"
        "}));"
    )
    assert "alpha final" in out["bodyA"]
    assert "beta" in out["bodyB"]


def test_code_preview_toggles_sandboxed_iframe() -> None:
    out = _run_node(
        f"import {{ CodePreviewController }} from '{_STATIC}code_preview.js';\n"
        "const feed = new FakeEl();\n"
        "const block = feed.appendChild(new FakeEl('div'));\n"
        "block.setAttribute('data-lang', 'xml');\n"
        "const code = block.appendChild(new FakeEl('code'));\n"
        "code.textContent = '<h1>Preview</h1><script>alert(1)</script>';\n"
        "const btn = block.appendChild(new FakeEl('button'));\n"
        "btn.setAttribute('data-code-preview', '');\n"
        "const ctl = new CodePreviewController(fakeDoc, feed);\n"
        "feed.listeners.click({ target: btn });\n"
        "const frame = block.children.find((c) => c.tagName === 'IFRAME');\n"
        "feed.listeners.click({ target: btn });\n"
        "const afterToggle = block.children.some((c) => c.tagName === 'IFRAME');\n"
        "const summary = frame\n"
        "  ? { tagName: frame.tagName, attrs: frame.attrs } : null;\n"
        "process.stdout.write(JSON.stringify({ frame: summary, afterToggle }));"
    )
    frame = out["frame"]
    assert frame is not None
    assert frame["attrs"].get("sandbox") == ""
    assert "allow-scripts" not in frame["attrs"].get("sandbox", "")
    assert "<h1>Preview</h1>" in frame["attrs"].get("srcdoc", "")
    assert out["afterToggle"] is False


def test_code_copy_falls_back_when_async_clipboard_missing() -> None:
    out = _run_node(
        f"import {{ CodePreviewController }} from '{_STATIC}code_preview.js';\n"
        "const makeBlock = () => {\n"
        "  const feed = new FakeEl();\n"
        "  const block = feed.appendChild(new FakeEl('div'));\n"
        "  block.setAttribute('data-lang', 'python');\n"
        "  const code = block.appendChild(new FakeEl('code'));\n"
        "  code.textContent = 'print(1)';\n"
        "  const btn = block.appendChild(new FakeEl('button'));\n"
        "  btn.setAttribute('data-code-copy', '');\n"
        "  return { feed, btn };\n"
        "};\n"
        "const calls = [];\n"
        "const docWithExec = Object.assign({}, fakeDoc, {\n"
        "  execCommand: (cmd) => { calls.push(cmd); return true; },\n"
        "});\n"
        "const a = makeBlock();\n"
        "new CodePreviewController(docWithExec, a.feed, { clipboard: null });\n"
        "a.feed.listeners.click({ target: a.btn });\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "const fallbackLabel = a.btn.textContent;\n"
        "const b = makeBlock();\n"
        "new CodePreviewController(fakeDoc, b.feed, { clipboard: null });\n"
        "b.feed.listeners.click({ target: b.btn });\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "process.stdout.write(JSON.stringify({\n"
        "  calls, fallbackLabel, unsupportedLabel: b.btn.textContent,\n"
        "}));"
    )
    assert out["calls"] == ["copy"]
    assert out["fallbackLabel"] == "已复制"
    assert out["unsupportedLabel"] == "失败"


def test_code_copy_falls_back_when_write_text_rejects() -> None:
    out = _run_node(
        f"import {{ CodePreviewController }} from '{_STATIC}code_preview.js';\n"
        "const calls = [];\n"
        "const doc = Object.assign({}, fakeDoc, {\n"
        "  execCommand: () => { calls.push('copy'); return true; },\n"
        "});\n"
        "const feed = new FakeEl();\n"
        "const block = feed.appendChild(new FakeEl('div'));\n"
        "block.setAttribute('data-lang', 'python');\n"
        "block.appendChild(new FakeEl('code')).textContent = 'x';\n"
        "const btn = block.appendChild(new FakeEl('button'));\n"
        "btn.setAttribute('data-code-copy', '');\n"
        "const rejecting = {\n"
        "  writeText: async () => { throw new Error('NotAllowedError'); },\n"
        "};\n"
        "new CodePreviewController(doc, feed, { clipboard: rejecting });\n"
        "feed.listeners.click({ target: btn });\n"
        "await new Promise((r) => setTimeout(r, 0));\n"
        "process.stdout.write(JSON.stringify({ calls, label: btn.textContent }));"
    )
    assert out["calls"] == ["copy"]
    assert out["label"] == "已复制"


def test_smart_scroll_pauses_when_reading_up_and_resumes_on_pill() -> None:
    out = _run_node(
        f"import {{ SmartScrollController }} from '{_STATIC}smart_scroll.js';\n"
        "const parent = new FakeEl();\n"
        "const feed = parent.appendChild(new FakeEl());\n"
        "feed.scrollHeight = 1000;\n"
        "feed.clientHeight = 400;\n"
        "const scroller = new SmartScrollController(fakeDoc, feed);\n"
        "scroller.follow();\n"
        "const pinnedTop = feed.scrollTop;\n"
        "feed.scrollTop = 200;\n"
        "feed.listeners.scroll();\n"
        "scroller.follow();\n"
        "const pausedTop = feed.scrollTop;\n"
        "const pill = parent.children.find(\n"
        "  (c) => c.className.includes('scroll-pill'));\n"
        "const pillShown = !pill.className.includes('hidden');\n"
        "pill.listeners.click();\n"
        "scroller.follow();\n"
        "const resumedTop = feed.scrollTop;\n"
        "const pillHiddenAfter = pill.className.includes('hidden');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  pinnedTop, pausedTop, pillShown, resumedTop, pillHiddenAfter,\n"
        "}));"
    )
    assert out["pinnedTop"] == 1000
    assert out["pausedTop"] == 200
    assert out["pillShown"] is True
    assert out["resumedTop"] == 1000
    assert out["pillHiddenAfter"] is True


def test_smooth_stream_handles_crlf_fences_without_phantom_block() -> None:
    out = _run_node(
        f"import {{ smoothStreamingText }} from '{_STATIC}fence_tracker.js';\n"
        "const closed = '```js\\r\\nconst a = 1;\\r\\n```';\n"
        "const open = '```js\\r\\nconst a = 1;';\n"
        "const after = closed + '\\r\\n\\r\\nAfter';\n"
        "process.stdout.write(JSON.stringify({\n"
        "  closed: smoothStreamingText(closed),\n"
        "  open: smoothStreamingText(open),\n"
        "  after: smoothStreamingText(after),\n"
        "}));"
    )
    assert out["closed"] == "```js\r\nconst a = 1;\r\n```"
    assert out["open"] == "```js\r\nconst a = 1;\n```"
    assert out["after"] == "```js\r\nconst a = 1;\r\n```\r\n\r\nAfter"


def test_feed_view_coalesces_non_delta_filter_and_scroll_into_raf() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ setRunningUi }} from '{_STATIC}controls.js';\n"
        "const rafs = mockAnimationFrames();\n"
        "const feedEl = fakeDoc.getElementById('feed');\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  onRunning: (r, l) => setRunningUi(fakeDoc, r, l),\n"
        "}, feedEl);\n"
        "feed.appendUserMessage('go', 't1');\n"
        "for (const fn of [...rafs.values()]) { fn(); }\n"
        "rafs.clear();\n"
        "let filterCalls = 0;\n"
        "let followCalls = 0;\n"
        "let scrollReads = 0;\n"
        "const origFilter = feed.applyFilter.bind(feed);\n"
        "feed.applyFilter = () => { filterCalls++; return origFilter(); };\n"
        "const origFollow = feed.scroller.follow.bind(feed.scroller);\n"
        "feed.scroller.follow = () => { followCalls++; return origFollow(); };\n"
        "Object.defineProperty(feedEl, 'scrollHeight', {\n"
        "  get: () => { scrollReads++; return 2000; },\n"
        "});\n"
        "for (let i = 1; i <= 200; i++) {\n"
        "  feed.applyEvent({\n"
        "    kind: 'step', task_id: 't1', specialist: 'main', seq: i + 1,\n"
        "    payload: { step: i, channel: 'tool_call', name: 'bash' },\n"
        "  });\n"
        "}\n"
        "const syncFollow = followCalls;\n"
        "const syncFilter = filterCalls;\n"
        "const pendingRafs = rafs.size;\n"
        "for (const fn of [...rafs.values()]) { fn(); }\n"
        "rafs.clear();\n"
        "const flushedFollow = followCalls;\n"
        "const flushedFilter = filterCalls;\n"
        "const flushedReads = scrollReads;\n"
        "feed.applyEvent({\n"
        "  kind: 'need_decision', task_id: 't1', specialist: 'main', seq: 202,\n"
        "  payload: { approval_id: 'ap_sync', text: 'ok?' },\n"
        "});\n"
        "const approvalSync = feed.approvalId;\n"
        "const followAfterDecision = followCalls - flushedFollow;\n"
        "feed.applyEvent({\n"
        "  kind: 'final', task_id: 't1', specialist: 'main', seq: 203,\n"
        "  payload: { text: 'done' },\n"
        "});\n"
        "const followAfterFinal = followCalls - flushedFollow - followAfterDecision;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  syncFollow, syncFilter, pendingRafs,\n"
        "  flushedFollow, flushedFilter, flushedReads, approvalSync,\n"
        "  followAfterDecision, followAfterFinal,\n"
        "  activeAfterFinal: feed.activeTasks.size,\n"
        "  approvalAfterFinal: feed.approvalId,\n"
        "  stopHidden: fakeDoc.getElementById('stopBtn')\n"
        "    .classList.contains('hidden'),\n"
        "}));"
    )
    assert out["syncFollow"] == 0
    assert out["syncFilter"] == 0
    assert 1 <= out["pendingRafs"] <= 2
    assert out["flushedFollow"] == 1
    assert out["flushedFilter"] <= 1
    assert out["flushedReads"] <= 4
    assert out["approvalSync"] == "ap_sync"
    assert out["followAfterDecision"] == 1
    assert out["followAfterFinal"] == 1
    assert out["activeAfterFinal"] == 0
    assert out["approvalAfterFinal"] == ""
    assert out["stopHidden"] is True


def test_stream_resolve_links_skips_prefix_relex_without_references() -> None:
    out = _run_node(
        f"import {{ createMarkdownRenderer }} from '{_STATIC}markdown.js';\n"
        "const render = createMarkdownRenderer();\n"
        "const stream = render.createStream();\n"
        "let prefixLexes = 0;\n"
        "const origLex = stream.cache.lex.bind(stream.cache);\n"
        "stream.cache.lex = (src, links) => {\n"
        "  if (src && src === stream.settledRaw) { prefixLexes++; }\n"
        "  return origLex(src, links);\n"
        "};\n"
        "stream.update('# T\\n\\nPara [missing] ref.\\n\\nTail', (t) => t);\n"
        "const firstPrefixLexes = prefixLexes;\n"
        "const origStringify = JSON.stringify;\n"
        "let linkStringifies = 0;\n"
        "JSON.stringify = (v, ...rest) => {\n"
        "  if (v && typeof v === 'object' && !Array.isArray(v)\n"
        "    && Object.keys(v).length === 0) {\n"
        "    linkStringifies++;\n"
        "  }\n"
        "  return origStringify(v, ...rest);\n"
        "};\n"
        "stream.update('# T\\n\\nPara [missing] ref.\\n\\nTail 1', (t) => t);\n"
        "stream.update(\n"
        "  '# T\\n\\nPara [missing] ref.\\n\\nTail 1 2', (t) => t,\n"
        ");\n"
        "JSON.stringify = origStringify;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  settledLen: stream.settledRaw.length,\n"
        "  firstPrefixLexes, prefixLexes, linkStringifies,\n"
        "}));"
    )
    assert out["settledLen"] > 0
    assert out["firstPrefixLexes"] == 0
    assert out["prefixLexes"] == 0
    assert out["linkStringifies"] == 0


def test_concurrent_specialists_delta_does_not_flicker_running_hook() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "const calls = [];\n"
        "feed.hooks.onRunning = (running, label) => calls.push([running, label]);\n"
        "for (let i = 0; i < 6; i += 1) {\n"
        "  for (const [tid, spec] of [['t_main', 'main'], ['t_coder', 'coder']]) {\n"
        "    feed.applyEvent({\n"
        "      kind: 'text_delta', task_id: tid, specialist: spec, seq: 10 + i,\n"
        "      payload: { delta: 'x', step: 1 },\n"
        "    });\n"
        "  }\n"
        "}\n"
        "feed.applyEvent({\n"
        "  kind: 'final', task_id: 't_main', specialist: 'main', seq: 30,\n"
        "  payload: { text: 'done' },\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'final', task_id: 't_coder', specialist: 'coder', seq: 31,\n"
        "  payload: { text: 'done' },\n"
        "});\n"
        "process.stdout.write(JSON.stringify({ calls }));"
    )
    calls = out["calls"]
    assert calls == [
        [True, "main · running"],
        [True, "main · running"],
        [True, "coder · running"],
        [False, ""],
    ]


def test_projected_dispatch_events_never_steal_main_scroller_follow() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const rafs = mockAnimationFrames();\n"
        "const feed = makeFeedView(FeedView, { activeAgent: () => 'main' });\n"
        "let follows = 0;\n"
        "feed.scroller.follow = () => { follows += 1; };\n"
        "const flushRafs = () => {\n"
        "  for (const [, fn] of [...rafs]) fn();\n"
        "  rafs.clear();\n"
        "};\n"
        "feed.applyEvent({\n"
        "  kind: 'task_started', task_id: 'd1', session_id: 's_c', specialist: 'coder',\n"
        "  payload: {\n"
        "    kind: 'dispatch', status: 'running', sender_specialist: 'main',\n"
        "    dispatch: { goal: '后台修单测', files: [], mode: 'async' },\n"
        "  },\n"
        "});\n"
        "flushRafs();\n"
        "const afterStart = follows;\n"
        "feed.applyEvent({\n"
        "  kind: 'step', task_id: 'd1', session_id: 's_c', specialist: 'coder',\n"
        "  payload: { step: 1, status: 'running', tools: [{ index: 0, name: 'bash', args_summary: 'pytest' }] },\n"
        "});\n"
        "flushRafs();\n"
        "const afterProjStep = follows;\n"
        "feed.applyEvent({\n"
        "  kind: 'agent_report', task_id: 'd1', session_id: 's_c', specialist: 'coder',\n"
        "  payload: { status: 'done', text: 'patched' },\n"
        "});\n"
        "const afterProjDone = follows;\n"
        "// Foreground main turn still follows on batched step and synchronously on final.\n"
        "feed.applyEvent({\n"
        "  kind: 'step', task_id: 't_main', session_id: 's_m', specialist: 'main',\n"
        "  payload: { step: 1, status: 'running' },\n"
        "});\n"
        "flushRafs();\n"
        "const afterMainStep = follows;\n"
        "feed.applyEvent({\n"
        "  kind: 'final', task_id: 't_main', session_id: 's_m', specialist: 'main',\n"
        "  payload: { text: 'done' },\n"
        "});\n"
        "const afterMainFinalSync = follows;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  afterStart, afterProjStep, afterProjDone, afterMainStep, afterMainFinalSync,\n"
        "}));"
    )
    assert out["afterStart"] == 0
    assert out["afterProjStep"] == 0
    assert out["afterProjDone"] == 0
    assert out["afterMainStep"] == 1
    assert out["afterMainFinalSync"] == 2


def test_standalone_non_delta_frames_flush_ui_without_delta_and_no_projected_follow() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const rafs = [];\n"
        "globalThis.requestAnimationFrame = (cb) => { rafs.push(cb); return rafs.length; };\n"
        "globalThis.cancelAnimationFrame = () => {};\n"
        "const flushRafs = () => { const q = rafs.splice(0); for (const cb of q) cb(16); };\n"
        "let follows = 0;\n"
        "const runningLabels = [];\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.scroller.follow = () => { follows += 1; };\n"
        "feed.hooks.activeAgent = () => 'main';\n"
        "feed.hooks.onRunning = (on, label) => runningLabels.push((on ? '1:' : '0:') + label);\n"
        "feed.applyHistory([\n"
        "  { task_id: 'u0', session_id: 's_m', specialist: 'main', kind: 'ingress', prompt: 'hi', status: 'done' },\n"
        "], []);\n"
        "// Standalone running state_sync with no text_delta must update running UI on rAF.\n"
        "feed.applyEvent({\n"
        "  kind: 'task_started', task_id: 'm1', session_id: 's_m', specialist: 'main',\n"
        "  payload: { kind: 'ingress', prompt: 'run', status: 'running' },\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'state_sync', task_id: 'm1', session_id: 's_m', specialist: 'main',\n"
        "  payload: { state: 'running' },\n"
        "});\n"
        "flushRafs();\n"
        "// Projected delta + step on non-focused specialist must never force scroll follow.\n"
        "feed.applyEvent({\n"
        "  kind: 'task_started', task_id: 'c1', session_id: 's_c', specialist: 'coder',\n"
        "  payload: { kind: 'dispatch', sender: 'main', prompt: 'sub', status: 'running', dispatch: { specialist: 'coder', goal: 'sub' } },\n"
        "});\n"
        "const beforeProj = follows;\n"
        "feed.applyEvent({\n"
        "  kind: 'text_delta', task_id: 'c1', session_id: 's_c', specialist: 'coder',\n"
        "  payload: { step: 1, delta: 'chunk' },\n"
        "});\n"
        "feed.applyEvent({\n"
        "  kind: 'step', task_id: 'c1', session_id: 's_c', specialist: 'coder',\n"
        "  payload: { step: 1, status: 'running' },\n"
        "});\n"
        "flushRafs();\n"
        "const afterProjDelta = follows;\n"
        "const projHidden = feed.turns.get('c1').root.classList.contains('hidden');\n"
        "process.stdout.write(JSON.stringify({ runningLabels, beforeProj, afterProjDelta, projHidden }));"
    )
    assert any(lbl.startswith("1:") for lbl in out["runningLabels"])
    assert out["beforeProj"] == out["afterProjDelta"]
