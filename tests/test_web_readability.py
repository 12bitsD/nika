"""Long-reply readability, prompt quick-index rail, and responsive layout contracts."""

from __future__ import annotations

from pathlib import Path

from nika.contracts import OutputEvent
from nika.runtime.history_view import compact_history_events
from tests.support import REPO_ROOT
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def _ev(step: int, delta: str, seq: int) -> OutputEvent:
    return OutputEvent(
        seq=seq,
        thread_key="web:read",
        task_id="t1",
        session_id="s1",
        specialist="main",
        kind="text_delta",
        payload={"step": step, "delta": delta},
        created_at="2026-12-08T00:00:00Z",
    )


def test_history_compaction_separates_deltas_across_steps() -> None:
    events = [
        _ev(1, "第一步先查配置。", 1),
        _ev(1, "继续看细节。", 2),
        _ev(2, "第二步发现兼容雷。\n", 3),
        _ev(3, "第三步给出方案。", 4),
    ]
    out = compact_history_events(events)
    assert len(out) == 1
    delta = out[0].payload["delta"]
    expected = "第一步先查配置。继续看细节。\n\n第二步发现兼容雷。\n\n第三步给出方案。"
    assert delta == expected


def test_markdown_single_newline_renders_line_break() -> None:
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        "process.stdout.write(JSON.stringify({ html: renderMarkdown('先查配置\\n再写清单') }));"
    )
    assert "<br" in out["html"]


def test_streaming_steps_break_paragraphs_and_long_reply_collapses() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "feed.onDelta({ task_id: 't1', specialist: 'main', session_id: 's1', payload: { step: 1, delta: '先查 trigger。' } });\n"
        "feed.onDelta({ task_id: 't1', specialist: 'main', session_id: 's1', payload: { step: 1, delta: '再查 canopy。' } });\n"
        "feed.onDelta({ task_id: 't1', specialist: 'main', session_id: 's1', payload: { step: 2, delta: '发现版本雷。' } });\n"
        "const view = feed.turns.get('t1');\n"
        "const composed = view.composeText();\n"
        "const longText = Array.from({ length: 18 }, (_, i) => '第 ' + (i + 1) + ' 段：' + '核对配置与接口细节'.repeat(8)).join('\\n\\n');\n"
        "feed.onFinal({ task_id: 't1', specialist: 'main', session_id: 's1', payload: { text: longText } });\n"
        "const firstBlock = view.body.children[0];\n"
        "const collapsedBefore = view.body.classList.contains('is-collapsed');\n"
        "const btn = view.slot.querySelector('.long-reply-toggle');\n"
        "const labelBefore = btn ? btn.textContent : '';\n"
        "if (btn) { btn.onclick(); }\n"
        "const expandedAfter = !view.body.classList.contains('is-collapsed');\n"
        "const sameBlock = view.body.children[0] === firstBlock;\n"
        "feed.onFinal({ task_id: 't2', specialist: 'main', session_id: 's1', payload: { text: '短回复不需要折叠。' } });\n"
        "const shortView = feed.turns.get('t2');\n"
        "const shortCollapsed = shortView.body.classList.contains('is-collapsed');\n"
        "const shortBtn = shortView.slot.querySelector('.long-reply-toggle');\n"
        "process.stdout.write(JSON.stringify({ composed, collapsedBefore, labelBefore, expandedAfter, sameBlock, shortCollapsed, shortBtn: Boolean(shortBtn) }));"
    )
    assert "先查 trigger。再查 canopy。\n\n发现版本雷。" in out["composed"]
    assert out["collapsedBefore"] is True
    assert "展开全文" in out["labelBefore"]
    assert out["expandedAfter"] is True
    assert out["sameBlock"] is True
    assert out["shortCollapsed"] is False
    assert out["shortBtn"] is False


def test_prompt_navigator_indexes_inputs_filters_agent_and_jumps() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ PromptNavigator }} from '{_STATIC}prompt_nav.js';\n"
        "let agent = 'main';\n"
        "const root = new FakeEl('main');\n"
        "const feed = makeFeedView(FeedView, { activeAgent: () => agent }, root);\n"
        "const nav = new PromptNavigator(fakeDoc, root);\n"
        "feed.onTaskStarted({ task_id: 'm1', specialist: 'main', session_id: 'sm', payload: { prompt: '先把评测环境整套 ready 掉，核对 trigger 和 kitty 的注册接口细节再写清单' } });\n"
        "feed.onTaskStarted({ task_id: 'c1', specialist: 'coder', session_id: 'sc', payload: { prompt: '检查代码仓改动' } });\n"
        "feed.onTaskStarted({ task_id: 'm2', specialist: 'main', session_id: 'sm', payload: { prompt: '继续把假电脑池部署上去' } });\n"
        "nav.sync(feed);\n"
        "const mainLabels = nav.list.children.map((b) => b.textContent);\n"
        "const jumped = [];\n"
        "const target = feed.turns.get('m1').userInputs[0].el;\n"
        "target.scrollIntoView = (opts) => jumped.push(opts.block);\n"
        "nav.list.children[0].onclick();\n"
        "const activeAfterClick = nav.list.children[0].classList.contains('active');\n"
        "const pinnedAfterJump = feed.scroller.pinned;\n"
        "nav.step(1);\n"
        "const activeAfterNext = nav.list.children[1].classList.contains('active');\n"
        "agent = 'coder';\n"
        "feed.applyFilter();\n"
        "nav.sync(feed);\n"
        "const coderLabels = nav.list.children.map((b) => b.textContent);\n"
        "process.stdout.write(JSON.stringify({ mainLabels, jumped, activeAfterClick, pinnedAfterJump, activeAfterNext, coderLabels }));"
    )
    assert len(out["mainLabels"]) == 2
    assert "#1" in out["mainLabels"][0]
    assert "评测环境" in out["mainLabels"][0]
    assert "#2" in out["mainLabels"][1]
    assert out["jumped"] == ["start", "start"]
    assert out["activeAfterClick"] is True
    assert out["pinnedAfterJump"] is False
    assert out["activeAfterNext"] is True
    assert len(out["coderLabels"]) == 1
    assert "检查代码仓改动" in out["coderLabels"][0]


def test_workbench_shell_has_prompt_rail_and_fluid_wide_breakpoints() -> None:
    html = (REPO_ROOT / "src/nika/web/static/index.html").read_text(
        encoding="utf-8"
    )
    css = (REPO_ROOT / "src/nika/web/static/styles.css").read_text(
        encoding="utf-8"
    )
    assert 'id="promptNavBtn"' in html
    assert 'id="promptNav"' in html
    assert 'class="studio-body"' in html
    assert ".prompt-nav" in css
    assert ".user-line.is-anchor-target" in css
    assert ".agent-body.is-collapsed" in css
    assert "max-width: 1440px" not in css
    assert "@media (min-width: 1680px)" in css


def test_long_reply_toggle_works_with_htmlcollection_children() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const feed = makeFeedView(FeedView);\n"
        "const view = feed.ensureTurn('t1', 'main', 's1');\n"
        "view.ensureBody();\n"
        "const errBox = feed.doc.createElement('div');\n"
        "errBox.className = 'err-box';\n"
        "view.slot.appendChild(errBox);\n"
        "const inserted = [];\n"
        "view.slot.children = { 0: view.head, 1: view.body, 2: errBox, length: 3 };\n"
        "view.slot.insertBefore = (node, ref) => { inserted.push({ cls: node.className, beforeErr: ref === errBox }); };\n"
        "let err = null;\n"
        "try { view.syncLongReply('长'.repeat(1600), false); } catch (e) { err = String(e); }\n"
        "process.stdout.write(JSON.stringify({ err, inserted }));"
    )
    assert out["err"] is None
    assert out["inserted"] == [
        {"cls": "long-reply-toggle", "beforeErr": True}
    ]


def test_history_retry_clears_notice_and_reapplies_idempotently() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        "const root = new FakeEl('main');\n"
        "const feed = makeFeedView(FeedView, {}, root);\n"
        "const nav = new ThreadNavigator('web:r', {\n"
        "  doc: fakeDoc, feed, model: { byKey: new Map(), select() {}, setCustomTitle() {} },\n"
        "  session: { noteSeq() {} },\n"
        "});\n"
        "const h = nav.sessionHandlers();\n"
        "h.onError('历史加载失败，请重试');\n"
        "h.onError('历史加载失败: 503');\n"
        "const noticesDuringError = root.querySelectorAll('.conn-notice').length;\n"
        "const data = {\n"
        "  latest_seq: 2,\n"
        "  turns: [{ task_id: 't1', specialist: 'main', session_id: 's1', status: 'done', prompt: '你好' }],\n"
        "  events: [{ seq: 2, kind: 'final', task_id: 't1', specialist: 'main', session_id: 's1', payload: { text: '回复正文' } }],\n"
        "};\n"
        "h.onHistory(data);\n"
        "h.onHistory(data);\n"
        "const view = feed.turns.get('t1');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  noticesDuringError,\n"
        "  noticesAfter: root.querySelectorAll('.conn-notice').length,\n"
        "  promptCount: view.userInputs.length,\n"
        "  bodyHtml: view.body.innerHTML,\n"
        "}));"
    )
    assert out["noticesDuringError"] == 1
    assert out["noticesAfter"] == 0
    assert out["promptCount"] == 1
    assert "回复正文" in out["bodyHtml"]


async def test_preview_bridge_step_advance_emits_no_unawaited_warning(
    tmp_path: Path,
) -> None:
    import asyncio
    import gc
    import warnings

    from nextloop import PreviewEvent, PreviewKind

    from nika.runtime.events import OutputEventBus, UnifiedPreviewBridge
    from nika.storage.db import NikaLedger

    ledger = NikaLedger(tmp_path / "bridge.db")
    bridge = UnifiedPreviewBridge(
        bus=OutputEventBus(ledger),
        thread_key="web:bridge",
        task_id="task_b",
        session_id="sess_b",
        specialist="main",
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        bridge.publish(
            PreviewEvent(
                stream_id="st",
                seq=1,
                session_id="sess_b",
                turn=1,
                step=2,
                attempt=1,
                kind=PreviewKind.ATTEMPT_STARTED,
            )
        )
        await asyncio.sleep(0.02)
        gc.collect()
        await bridge.flush()
    await ledger.close()
    unawaited = [
        str(w.message)
        for w in caught
        if "was never awaited" in str(w.message)
    ]
    assert unawaited == []


def test_composer_bottom_aligns_with_feed_column_when_rail_open() -> None:
    css = (REPO_ROOT / "src/nika/web/static/styles.css").read_text(
        encoding="utf-8"
    )
    assert ".studio-body.prompt-nav-closed ~ .studio-bottom" in css
    assert "padding-right: calc(var(--ws-drawer-w) + 28px)" in css
    assert "padding: 0 28px 14px;" in css


def test_prompt_nav_separates_peer_callbacks_by_source_metadata() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ PromptNavigator }} from '{_STATIC}prompt_nav.js';\n"
        f"import {{ resolveTurnSource }} from '{_STATIC}turn_view.js';\n"
        "let agent = 'main';\n"
        "const root = new FakeEl('main');\n"
        "const feed = makeFeedView(FeedView, { activeAgent: () => agent }, root);\n"
        "const nav = new PromptNavigator(fakeDoc, root);\n"
        "feed.applyHistory([\n"
        "  { task_id: 'u1', kind: 'ingress', sender: 'user', specialist: 'main', session_id: 'sm', status: 'done', prompt: '帮我排查分身回调混排的问题', first_seq: 1, last_seq: 2 },\n"
        "  { task_id: 'd1', kind: 'dispatch', sender: 'agent', sender_specialist: 'main', specialist: 'coder', session_id: 'sc', status: 'done', prompt: '[Dispatch] 检查代码仓改动', dispatch: { goal: '检查代码仓改动', files: [] }, first_seq: 3, last_seq: 4 },\n"
        "  { task_id: 'p1', kind: 'dispatch', sender: 'peer_reply', sender_specialist: 'coder', specialist: 'main', session_id: 'sm', status: 'done', prompt: '[异步回包 | peer_reply_d1] 检查完成', first_seq: 5, last_seq: 6 },\n"
        "  { task_id: 'c1', kind: 'consult', sender: 'consult', sender_specialist: 'main', specialist: 'eval', session_id: 'se', status: 'done', prompt: '请盲审这个补丁', first_seq: 7, last_seq: 8 },\n"
        "  { task_id: 'p2', kind: 'dispatch', origin_call_id: 'peer_reply_d2', sender_specialist: 'eval', specialist: 'main', session_id: 'sm', status: 'done', prompt: '旧版无 sender 字段的回包', first_seq: 9, last_seq: 10 },\n"
        "  { task_id: 'u2', kind: 'ingress', sender: 'user', specialist: 'main', session_id: 'sm', status: 'done', prompt: '继续收尾', first_seq: 11, last_seq: 12 },\n"
        "], []);\n"
        "feed.onSteerEcho('p1', 'main', 'sm', '顺便补一条回归');\n"
        "nav.sync(feed);\n"
        "const userLabels = nav.list.children.map((b) => b.textContent);\n"
        "const headerCount = nav.count.textContent;\n"
        "const peerHiddenByDefault = nav.peerList.classList.contains('hidden');\n"
        "const peerExpandedAttr = nav.peerToggle.getAttribute('aria-expanded');\n"
        "const peerCount = nav.peerCount.textContent;\n"
        "const peerSectionVisible = !nav.peerSection.classList.contains('hidden');\n"
        "nav.peerToggle.onclick();\n"
        "const peerLabels = nav.peerList.children.map((b) => b.textContent);\n"
        "const jumps = [];\n"
        "const replyEl = feed.turns.get('p1').userInputs[0].el;\n"
        "replyEl.scrollIntoView = (opts) => jumps.push('reply:' + opts.block);\n"
        "const cardEl = feed.turns.get('d1').dispatchCard.root;\n"
        "cardEl.scrollIntoView = (opts) => jumps.push('card:' + opts.block);\n"
        "nav.peerList.children[1].onclick();\n"
        "const replyFlashed = replyEl.classList.contains('is-prompt-anchor-target');\n"
        "const peerActive = nav.peerList.children[1].classList.contains('active');\n"
        "nav.peerList.children[0].onclick();\n"
        "const cardFlashed = cardEl.classList.contains('is-prompt-anchor-target');\n"
        "const replyUnflashed = !replyEl.classList.contains('is-prompt-anchor-target');\n"
        "nav.setActive(-1);\n"
        "nav.step(1);\n"
        "const firstStep = nav.list.children[0].classList.contains('active');\n"
        "nav.step(1);\n"
        "const secondStepText = nav.items[nav.activeIdx].input.text;\n"
        "const handoffRole = resolveTurnSource({ kind: 'dispatch', sender: 'handoff' }).role;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  userLabels, headerCount, peerHiddenByDefault, peerExpandedAttr, peerCount, peerSectionVisible,\n"
        "  peerLabels, jumps, replyFlashed, peerActive, cardFlashed, replyUnflashed,\n"
        "  firstStep, secondStepText, handoffRole,\n"
        "}));"
    )
    assert len(out["userLabels"]) == 3
    assert "分身回调混排" in out["userLabels"][0]
    assert "顺便补一条回归" in out["userLabels"][1]
    assert "继续收尾" in out["userLabels"][2]
    assert out["headerCount"] == "3"
    assert out["peerSectionVisible"] is True
    assert out["peerHiddenByDefault"] is True
    assert out["peerExpandedAttr"] == "false"
    assert out["peerCount"] == "3"
    assert len(out["peerLabels"]) == 3
    assert "检查代码仓改动" in out["peerLabels"][0]
    assert "coder" in out["peerLabels"][1]
    assert "旧版无 sender 字段的回包" in out["peerLabels"][2]
    assert out["jumps"] == ["reply:start", "reply:start", "card:center", "card:center"]
    assert out["replyFlashed"] is True
    assert out["peerActive"] is True
    assert out["cardFlashed"] is True
    assert out["replyUnflashed"] is True
    assert out["firstStep"] is True
    assert out["secondStepText"] == "顺便补一条回归"
    assert out["handoffRole"] == "peer"


def test_prompt_nav_review_fixes_anchor_sources_split_and_empty_state() -> None:
    css = (REPO_ROOT / "src/nika/web/static/styles.css").read_text(
        encoding="utf-8"
    )
    peer_rule = css.split(".prompt-nav-peer {", 1)[1].split("}", 1)[0]
    list_rule = css.split(".prompt-nav-list {", 1)[1].split("}", 1)[0]
    assert "max-height:" in peer_rule
    assert "flex: 0 0 auto;" in peer_rule
    assert "flex: 1 1 0;" in list_rule
    assert "min-height: 0" in list_rule

    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ PromptNavigator }} from '{_STATIC}prompt_nav.js';\n"
        f"import {{ resolveTurnSource }} from '{_STATIC}turn_view.js';\n"
        "let width = 1400;\n"
        "const win = { innerWidth: 1400, matchMedia: (q) => ({ matches: q.includes('1680') ? width >= 1680 : false }) };\n"
        "const doc = { ...fakeDoc, defaultView: win };\n"
        "const root = new FakeEl('main');\n"
        "root.getBoundingClientRect = () => ({ top: 0, bottom: 600 });\n"
        "const feed = makeFeedView(FeedView, { activeAgent: () => 'coder' }, root);\n"
        "let closed = 0;\n"
        "const nav = new PromptNavigator(doc, root, null, {\n"
        "  onCloseOverlay: () => { closed += 1; },\n"
        "  isWide: () => false,\n"
        "  isOverlayOpen: () => false,\n"
        "});\n"
        "feed.applyHistory([\n"
        "  { task_id: 'd1', kind: 'dispatch', sender: 'agent', sender_specialist: 'main', specialist: 'coder', session_id: 'sc', status: 'done', prompt: '首个派单', dispatch: { goal: '首个派单目标', files: [] }, first_seq: 1, last_seq: 1 },\n"
        "  { task_id: 'h1', kind: 'dispatch', sender: 'handoff', sender_specialist: 'main', specialist: 'coder', session_id: 'sc', status: 'done', prompt: '转交的任务', dispatch: { goal: '转交的任务目标', files: [] }, first_seq: 2, last_seq: 2 },\n"
        "  { task_id: 'u1', kind: 'ingress', sender: 'user', specialist: 'coder', session_id: 'sc', status: 'running', prompt: '本人第一句', first_seq: 3, last_seq: 3 },\n"
        "  { task_id: 'u2', kind: 'ingress', sender: 'user', specialist: 'coder', session_id: 'sc', status: 'done', prompt: '本人第二句', first_seq: 5, last_seq: 5 },\n"
        "], []);\n"
        "feed.handleSteerSync({ task_id: 'u1', specialist: 'coder' }, { state: 'steered', source: 'github', text: 'CI 红了请关注' }, 'u1', 'sc');\n"
        "feed.handleSteerSync({ task_id: 'u1', specialist: 'coder' }, { state: 'steered', source: 'feishu', text: '本人飞书插话' }, 'u1', 'sc');\n"
        "nav.sync(feed);\n"
        "const userTexts = nav.items.map((e) => e.input.text);\n"
        "const peerTexts = nav.peerItems.map((e) => e.input.text);\n"
        "nav.peerToggle.onclick();\n"
        "nav.peerList.children[0].onclick();\n"
        "const closedInSplit = closed;\n"
        "const anchorBeforeFirst = nav.activeIdx;\n"
        "const stepJumps = [];\n"
        "nav.items.forEach((e, i) => { e.flashEl.scrollIntoView = () => stepJumps.push(i); });\n"
        "nav.step(1);\n"
        "const stepAfterPeer = stepJumps.slice();\n"
        "nav.jumpTo(0);\n"
        "feed.scroller.pinned = false;\n"
        "feed.applyHistory([{ task_id: 'p_new', kind: 'dispatch', sender: 'peer_reply', sender_specialist: 'main', specialist: 'coder', session_id: 'sc', status: 'done', prompt: '新到的回包', first_seq: 9, last_seq: 9 }], [], { historicalOnly: true });\n"
        "const anchorAfterCallback = nav.activeIdx;\n"
        "const wishRole = resolveTurnSource({ kind: 'dispatch', sender: 'wish' }).role;\n"
        "const legacyConsultRole = resolveTurnSource({ kind: 'consult' }).role;\n"
        "feed.reset();\n"
        "nav.sync(feed);\n"
        "const emptyExpanded = nav.peerToggle.getAttribute('aria-expanded');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  userTexts, peerTexts, closedInSplit, anchorBeforeFirst, stepAfterPeer,\n"
        "  anchorAfterCallback, wishRole, legacyConsultRole, emptyExpanded,\n"
        "}));"
    )
    assert out["userTexts"] == ["本人第一句", "本人飞书插话", "本人第二句"]
    assert out["peerTexts"] == ["首个派单目标", "转交的任务目标", "CI 红了请关注"]
    assert out["closedInSplit"] == 0
    assert out["anchorBeforeFirst"] == -1
    assert out["stepAfterPeer"] == [0, 0]
    assert out["anchorAfterCallback"] == 0
    assert out["wishRole"] == "peer"
    assert out["legacyConsultRole"] == "peer"
    assert out["emptyExpanded"] == "false"


def test_prompt_nav_keeps_user_anchor_at_callbacks_and_rebinds_after_reload() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ PromptNavigator }} from '{_STATIC}prompt_nav.js';\n"
        "const root = new FakeEl('main');\n"
        "root.getBoundingClientRect = () => ({ top: 0, bottom: 600 });\n"
        "const feed = makeFeedView(FeedView, { activeAgent: () => 'main' }, root);\n"
        "const nav = new PromptNavigator(fakeDoc, root);\n"
        "const wire = () => [\n"
        "  { task_id: 'u1', kind: 'ingress', sender: 'user', specialist: 'main', session_id: 'sm', status: 'done', prompt: '第一问', first_seq: 1, last_seq: 1 },\n"
        "  { task_id: 'u2', kind: 'ingress', sender: 'user', specialist: 'main', session_id: 'sm', status: 'done', prompt: '第二问', first_seq: 3, last_seq: 3 },\n"
        "  { task_id: 'u3', kind: 'ingress', sender: 'user', specialist: 'main', session_id: 'sm', status: 'done', prompt: '第三问', first_seq: 5, last_seq: 5 },\n"
        "  { task_id: 'p1', kind: 'dispatch', sender: 'peer_reply', sender_specialist: 'coder', specialist: 'main', session_id: 'sm', status: 'done', prompt: '第三问下的回包', first_seq: 7, last_seq: 7 },\n"
        "  { task_id: 'u4', kind: 'ingress', sender: 'user', specialist: 'main', session_id: 'sm', status: 'done', prompt: '第四问', first_seq: 9, last_seq: 9 },\n"
        "  { task_id: 'u5', kind: 'ingress', sender: 'user', specialist: 'main', session_id: 'sm', status: 'done', prompt: '第五问', first_seq: 11, last_seq: 11 },\n"
        "];\n"
        "feed.applyHistory(wire(), []);\n"
        "nav.sync(feed);\n"
        "const jumps = [];\n"
        "nav.items.forEach((item, i) => { item.flashEl.scrollIntoView = () => { root.scrollTop = 200 + i * 100; jumps.push(i); }; });\n"
        "const setTops = (userTops, peerTops) => {\n"
        "  nav.items.forEach((item, i) => { item.view.root.getBoundingClientRect = () => ({ top: userTops[i] }); });\n"
        "  nav.peerItems.forEach((item, i) => { item.view.root.getBoundingClientRect = () => ({ top: peerTops[i] }); });\n"
        "};\n"
        "feed.scroller.pinned = false;\n"
        "root.scrollTop = 420;\n"
        "setTops([-300, -120, 20, 260, 480], [80]);\n"
        "nav.updateSpy();\n"
        "const anchorAtCallback = nav.activeIdx;\n"
        "const userHighlightWhileCollapsed = nav.list.children.map((b) => b.classList.contains('active'));\n"
        "const peerStillCollapsed = nav.peerList.classList.contains('hidden');\n"
        "nav.step(-1);\n"
        "nav.updateSpy();\n"
        "root.scrollTop = 420;\n"
        "setTops([-300, -120, 20, 260, 480], [80]);\n"
        "nav.updateSpy();\n"
        "nav.step(1);\n"
        "const sigBeforeReload = nav.sig;\n"
        "feed.reset();\n"
        "feed.applyHistory(wire(), []);\n"
        "nav.sync(feed);\n"
        "const sigUnchanged = nav.sig === sigBeforeReload;\n"
        "const reboundToLiveDom = nav.items[0].flashEl === feed.turns.get('u1').userInputs[0].el;\n"
        "const freshEl = feed.turns.get('u1').userInputs[0].el;\n"
        "let freshClicked = false;\n"
        "freshEl.scrollIntoView = () => { freshClicked = true; };\n"
        "nav.list.children[0].onclick();\n"
        "process.stdout.write(JSON.stringify({\n"
        "  anchorAtCallback, userHighlightWhileCollapsed, peerStillCollapsed,\n"
        "  jumps, sigUnchanged, reboundToLiveDom, freshClicked,\n"
        "}));"
    )
    assert out["anchorAtCallback"] == 2
    assert out["userHighlightWhileCollapsed"] == [False, False, True, False, False]
    assert out["peerStillCollapsed"] is True
    assert out["jumps"] == [1, 1, 3, 3]
    assert out["sigUnchanged"] is True
    assert out["reboundToLiveDom"] is True
    assert out["freshClicked"] is True


def test_prompt_nav_cv_skipped_rects_alt_keys_and_machine_ingress() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ PromptNavigator, shouldStepPromptNav }} from '{_STATIC}prompt_nav.js';\n"
        "const root = new FakeEl('main');\n"
        "root.getBoundingClientRect = () => ({ top: 0, bottom: 600 });\n"
        "const feed = makeFeedView(FeedView, { activeAgent: () => 'main' }, root);\n"
        "const nav = new PromptNavigator(fakeDoc, root);\n"
        "feed.applyHistory([\n"
        "  { task_id: 'u1', kind: 'ingress', sender: 'user', specialist: 'main', session_id: 'sm', status: 'running', prompt: '甲', first_seq: 1, last_seq: 1 },\n"
        "  { task_id: 'w1', kind: 'ingress', sender: 'user', origin_event_id: 'watch_notify:w9:2', specialist: 'main', session_id: 'sm', status: 'done', prompt: 'Watch 触发：CI 失败', first_seq: 2, last_seq: 2 },\n"
        "  { task_id: 'c1', kind: 'ingress', sender: 'user', origin_event_id: 'cron:s1:123', specialist: 'main', session_id: 'sm', status: 'done', prompt: '定时检查', first_seq: 3, last_seq: 3 },\n"
        "  { task_id: 'u2', kind: 'ingress', sender: 'user', specialist: 'main', session_id: 'sm', status: 'running', prompt: '乙', first_seq: 4, last_seq: 4 },\n"
        "  { task_id: 'u3', kind: 'ingress', sender: 'user', specialist: 'main', session_id: 'sm', status: 'done', prompt: '丙', first_seq: 6, last_seq: 6 },\n"
        "], []);\n"
        "feed.handleSteerSync({ task_id: 'u1', specialist: 'main' }, { state: 'steered', source: 'web', text: '继续' }, 'u1', 'sm');\n"
        "feed.handleSteerSync({ task_id: 'u2', specialist: 'main' }, { state: 'steered', source: 'web', text: '继续' }, 'u2', 'sm');\n"
        "nav.sync(feed);\n"
        "const userTexts = nav.items.map((e) => e.input.text);\n"
        "const peerTexts = nav.peerItems.map((e) => e.input.text);\n"
        "// Simulate content-visibility:auto skipped subtrees: child rects are 0,\n"
        "// only turn roots carry layout positions.\n"
        "const turnTops = { u1: -400, w1: -250, c1: -150, u2: -40, u3: 600 };\n"
        "for (const view of new Set(feed.turns.values())) {\n"
        "  view.root.getBoundingClientRect = () => ({ top: turnTops[view.key] ?? 1200 });\n"
        "  for (const inp of view.userInputs) { inp.el.getBoundingClientRect = () => ({ top: 0 }); }\n"
        "}\n"
        "feed.scroller.pinned = false;\n"
        "nav.updateSpy();\n"
        "const spyIdxWithSkippedChildren = nav.activeIdx;\n"
        "const secondContinueIdx = nav.items.findIndex((e, i) => e.input.text === '继续' && i > 2);\n"
        "nav.setActive(secondContinueIdx);\n"
        "feed.applyHistory([{ task_id: 'p9', kind: 'dispatch', sender: 'peer_reply', sender_specialist: 'coder', specialist: 'main', session_id: 'sm', status: 'done', prompt: '回包', first_seq: 9, last_seq: 9 }], [], { historicalOnly: true });\n"
        "const anchorOnSecondContinue = nav.activeIdx === secondContinueIdx;\n"
        "nav.peerToggle.onclick();\n"
        "const watchPeerIdx = nav.peerItems.findIndex((e) => e.input.text.includes('Watch'));\n"
        "nav.peerList.children[watchPeerIdx].onclick();\n"
        "const anchorAfterPeerJump = nav.activeIdx;\n"
        "// DispatchCard with a user steer on the same task remains in callbacks.\n"
        "feed.applyHistory([{ task_id: 'd1', kind: 'dispatch', sender: 'agent', sender_specialist: 'main', specialist: 'main', session_id: 'sm', status: 'running', prompt: '派单', dispatch: { goal: '卡片目标', files: [] }, first_seq: 10, last_seq: 10 }], [], { historicalOnly: true });\n"
        "feed.handleSteerSync({ task_id: 'd1', specialist: 'main' }, { state: 'steered', source: 'web', text: '给卡片的插话' }, 'd1', 'sm');\n"
        "nav.sync(feed);\n"
        "const finalUserTexts = nav.items.map((e) => e.input.text);\n"
        "const cardStillIndexed = nav.peerItems.some((e) => e.input.isDispatch && e.view.key === 'd1');\n"
        "const mkTarget = (matches) => ({ closest: (sel) => sel.split(',').some((s) => matches.includes(s.trim())) ? {} : null });\n"
        "const navBtnTarget = mkTarget(['#wsDrawer', '#promptNav']);\n"
        "const otherDrawerTarget = mkTarget(['#wsDrawer']);\n"
        "const textareaTarget = mkTarget(['textarea', '#wsDrawer']);\n"
        "const keys = {\n"
        "  navBtn: shouldStepPromptNav({ altKey: true, key: 'ArrowUp', target: navBtnTarget }),\n"
        "  otherDrawer: shouldStepPromptNav({ altKey: true, key: 'ArrowUp', target: otherDrawerTarget }),\n"
        "  textarea: shouldStepPromptNav({ altKey: true, key: 'ArrowUp', target: textareaTarget }),\n"
        "  plainKey: shouldStepPromptNav({ altKey: false, key: 'ArrowUp', target: navBtnTarget }),\n"
        "};\n"
        "process.stdout.write(JSON.stringify({\n"
        "  userTexts, finalUserTexts, peerTexts, spyIdxWithSkippedChildren, secondContinueIdx,\n"
        "  anchorOnSecondContinue, anchorAfterPeerJump, cardStillIndexed, keys,\n"
        "}));"
    )
    assert out["userTexts"] == ["甲", "继续", "乙", "继续", "丙"]
    assert out["finalUserTexts"] == ["甲", "继续", "乙", "继续", "丙", "给卡片的插话"]
    assert out["peerTexts"] == ["Watch 触发：CI 失败", "定时检查"]
    assert out["spyIdxWithSkippedChildren"] == 3
    assert out["secondContinueIdx"] == 3
    assert out["anchorOnSecondContinue"] is True
    assert out["anchorAfterPeerJump"] == 1
    assert out["cardStillIndexed"] is True
    assert out["keys"] == {
        "navBtn": True,
        "otherDrawer": False,
        "textarea": False,
        "plainKey": False,
    }


def test_prompt_nav_split_pin_top_restore_focus_and_watch_steer() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ PromptNavigator }} from '{_STATIC}prompt_nav.js';\n"
        f"import {{ WorkspaceDrawerController }} from '{_STATIC}workspace_drawer.js';\n"
        f"import {{ ComposerController }} from '{_STATIC}composer.js';\n"
        "const body = fakeDoc.createElement('div');\n"
        "body.className = 'studio-body';\n"
        "fakeDoc.querySelector = (sel) => sel === '.studio-body' ? body : null;\n"
        "fakeDoc.getElementById('wsRollbackOverlay').classList.add('hidden');\n"
        "const win = { innerWidth: 1400, addEventListener() {}, matchMedia: () => ({ matches: false }) };\n"
        "const api = { threadKey: 'web:t', setThread() {}, invalidate() {}, gitStatus: async () => ({ available: false }), touched: async () => ({ files: [] }), gitLog: async () => ({ commits: [] }), meta: async () => ({ available: false }) };\n"
        "const composer = makeComposer(ComposerController);\n"
        "const drawer = new WorkspaceDrawerController(fakeDoc, win, { api, composer });\n"
        "drawer.openTab('prompts');\n"
        "drawer._splitPinned = true;\n"
        "body.classList.add('ws-drawer-open', 'ws-drawer-split');\n"
        "const root = fakeDoc.getElementById('feed');\n"
        "root.getBoundingClientRect = () => ({ top: 0, bottom: 600 });\n"
        "const feed = makeFeedView(FeedView, { activeAgent: () => 'main' }, root);\n"
        "const nav = new PromptNavigator(fakeDoc, root, fakeDoc.getElementById('promptNav'), {\n"
        "  onToggle: () => drawer.toggle('prompts'),\n"
        "  onCloseOverlay: () => drawer.closeOverlay(),\n"
        "  isWide: () => drawer.isWide(),\n"
        "  isOverlayOpen: () => Boolean(drawer.isOverlayOpen() && !drawer.isSplitOpen()),\n"
        "});\n"
        "const turns = Array.from({ length: 24 }, (_, i) => ({\n"
        "  task_id: 'u' + i, kind: 'ingress', sender: 'user', specialist: 'main', session_id: 'sm',\n"
        "  status: 'done', prompt: '问题 ' + i, first_seq: i + 1, last_seq: i + 1,\n"
        "}));\n"
        "feed.applyHistory(turns, []);\n"
        "nav.sync(feed);\n"
        "const splitStaysOpenOnJump = () => {\n"
        "  root.scrollTop = 9000;\n"
        "  nav.items[0].flashEl.scrollIntoView = () => { root.scrollTop = 12; };\n"
        "  nav.jumpTo(0);\n"
        "  return body.classList.contains('ws-drawer-open') && drawer.isSplitOpen();\n"
        "};\n"
        "const splitOpenAfterClick = splitStaysOpenOnJump();\n"
        "// Simulate switching back to a >=20-turn thread parked at scrollTop=0:\n"
        "// restore(0) emits no scroll event, and the second sync() sees same sig.\n"
        "nav.setActive(23);\n"
        "for (const view of new Set(feed.turns.values())) {\n"
        "  const seq = view.firstSeq;\n"
        "  view.root.getBoundingClientRect = () => ({ top: seq <= 3 ? seq * 20 : 500 + seq * 100 });\n"
        "}\n"
        "feed.scroller.restore(0);\n"
        "nav.sync(feed);\n"
        "const activeAtTopAfterRestore = nav.activeIdx;\n"
        "// FindBar highlight on another node must survive PromptNavigator.flash().\n"
        "const findNode = nav.items[5].flashEl;\n"
        "findNode.classList.add('is-anchor-target');\n"
        "nav.flash(nav.items[0].flashEl);\n"
        "const findHighlightKept = findNode.classList.contains('is-anchor-target');\n"
        "// Prepend older turns while a button is focused: keep focus & scrollTop.\n"
        "nav.list.scrollTop = 180;\n"
        "const targetBtn = nav.list.children[10];\n"
        "targetBtn.focus();\n"
        "const focusedTaskKey = nav.items[10].view.key;\n"
        "feed.applyHistory([{ task_id: 'old0', kind: 'ingress', sender: 'user', specialist: 'main', session_id: 'sm', status: 'done', prompt: '更早的问题', first_seq: 0, last_seq: 0 }], [], { historicalOnly: true, preserveScroll: true });\n"
        "feed.placeTurn(feed.turns.get('old0'), 0);\n"
        "nav.sync(feed);\n"
        "const focusedAfterPrepend = fakeDoc.activeElement?.textContent || '';\n"
        "const expectedSnippet = nav.items.find((e) => e.view.key === focusedTaskKey)?.input.text || '';\n"
        "const scrollKept = nav.list.scrollTop;\n"
        "// Watch steer arrives as source='web' + origin_event_id='watch_notify:...'.\n"
        "feed.handleSteerSync({ task_id: 'u23', specialist: 'main' }, { state: 'steered', source: 'web', origin_event_id: 'watch_notify:w3:1', text: 'Watch 唤醒插话' }, 'u23', 'sm');\n"
        "nav.sync(feed);\n"
        "const watchSteerRole = nav.peerItems.some((e) => e.input.text === 'Watch 唤醒插话');\n"
        "const watchSteerNotUser = !nav.items.some((e) => e.input.text === 'Watch 唤醒插话');\n"
        "process.stdout.write(JSON.stringify({\n"
        "  splitOpenAfterClick, activeAtTopAfterRestore, findHighlightKept,\n"
        "  focusedAfterPrepend, expectedSnippet, scrollKept, watchSteerRole, watchSteerNotUser,\n"
        "}));"
    )
    assert out["splitOpenAfterClick"] is True
    assert out["activeAtTopAfterRestore"] == 2
    assert out["findHighlightKept"] is True
    assert out["expectedSnippet"] in out["focusedAfterPrepend"]
    assert out["scrollKept"] == 180
    assert out["watchSteerRole"] is True
    assert out["watchSteerNotUser"] is True


def test_prompt_nav_replay_guard_modal_keys_instant_jump_and_class_isolation() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ PromptNavigator, shouldStepPromptNav }} from '{_STATIC}prompt_nav.js';\n"
        "const rafQueue = [];\n"
        "const win = { requestAnimationFrame: (fn) => { rafQueue.push(fn); return rafQueue.length; } };\n"
        "const doc = { ...fakeDoc, defaultView: win };\n"
        "const root = new FakeEl('main');\n"
        "root.getBoundingClientRect = () => ({ top: 0, bottom: 600 });\n"
        "let indexCalls = 0;\n"
        "const feed = makeFeedView(FeedView, {\n"
        "  activeAgent: () => 'main',\n"
        "  onPromptIndex: () => { indexCalls += 1; },\n"
        "}, root);\n"
        "feed.applyHistory([\n"
        "  { task_id: 'u1', kind: 'ingress', sender: 'user', specialist: 'main', session_id: 'sm', status: 'running', prompt: '甲', first_seq: 1, last_seq: 1 },\n"
        "], [\n"
        "  { kind: 'state_sync', task_id: 'u1', specialist: 'main', session_id: 'sm', seq: 2, payload: { state: 'steered', source: 'web', text: '回放插话1' } },\n"
        "  { kind: 'state_sync', task_id: 'u1', specialist: 'main', session_id: 'sm', seq: 3, payload: { state: 'steered', source: 'web', text: '回放插话2' } },\n"
        "]);\n"
        "const replayIndexCalls = indexCalls;\n"
        "feed.handleSteerSync({ task_id: 'u1', specialist: 'main' }, { state: 'steered', source: 'web', text: '实时插话' }, 'u1', 'sm');\n"
        "const liveIndexCalls = indexCalls - replayIndexCalls;\n"
        "const nav = new PromptNavigator(doc, root);\n"
        "nav.sync(feed);\n"
        "feed.scroller.state = { mode: 'PINNED', pillVisible: false, lastGesture: 'DOWN' };\n"
        "const targetEl = nav.items[1].flashEl;\n"
        "const behaviors = [];\n"
        "targetEl.scrollIntoView = (opts) => {\n"
        "  behaviors.push(opts.behavior);\n"
        "  nav.setActive(0);\n"
        "};\n"
        "targetEl.classList.add('is-anchor-target');\n"
        "nav.jumpTo(1);\n"
        "while (rafQueue.length) rafQueue.shift()();\n"
        "const activeAfterRaf = nav.activeIdx;\n"
        "const lastGestureAfterJump = feed.scroller.state.lastGesture;\n"
        "const modeAfterJump = feed.scroller.mode;\n"
        "const findClassKept = targetEl.classList.contains('is-anchor-target');\n"
        "const promptClassAdded = targetEl.classList.contains('is-prompt-anchor-target');\n"
        "const cfgBtnTarget = { closest: (sel) => sel.split(',').some((s) => s.trim() === '#modelCfgOverlay') ? {} : null };\n"
        "const modalChecks = {\n"
        "  cfgTarget: shouldStepPromptNav({ altKey: true, key: 'ArrowDown', target: cfgBtnTarget }),\n"
        "  modalFlag: shouldStepPromptNav({ altKey: true, key: 'ArrowDown', target: null }, { modalOpen: true }),\n"
        "};\n"
        "process.stdout.write(JSON.stringify({\n"
        "  replayIndexCalls, liveIndexCalls, behaviors, activeAfterRaf,\n"
        "  lastGestureAfterJump, modeAfterJump, findClassKept, promptClassAdded, modalChecks,\n"
        "}));"
    )
    assert out["replayIndexCalls"] == 1
    assert out["liveIndexCalls"] == 1
    assert out["behaviors"] == ["instant", "instant"]
    assert out["activeAfterRaf"] == 1
    assert out["lastGestureAfterJump"] == "NONE"
    assert out["modeAfterJump"] == "READING"
    assert out["findClassKept"] is True
    assert out["promptClassAdded"] is True
    assert out["modalChecks"] == {"cfgTarget": False, "modalFlag": False}


def test_prompt_nav_resolves_distant_steer_within_same_rendered_turn() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ PromptNavigator }} from '{_STATIC}prompt_nav.js';\n"
        "const root = new FakeEl('main');\n"
        "root.getBoundingClientRect = () => ({ top: 0, bottom: 600 });\n"
        "const feed = makeFeedView(FeedView, { activeAgent: () => 'main' }, root);\n"
        "const nav = new PromptNavigator(fakeDoc, root);\n"
        "feed.applyHistory([\n"
        "  { task_id: 'u1', kind: 'ingress', sender: 'user', specialist: 'main', session_id: 'sm', status: 'running', prompt: '顶部首条输入', first_seq: 1, last_seq: 1 },\n"
        "  { task_id: 'u2', kind: 'ingress', sender: 'user', specialist: 'main', session_id: 'sm', status: 'done', prompt: '更下方的输入', first_seq: 5, last_seq: 5 },\n"
        "], []);\n"
        "feed.handleSteerSync({ task_id: 'u1', specialist: 'main' }, { state: 'steered', source: 'web', text: '同轮 3000px 下的插话' }, 'u1', 'sm');\n"
        "nav.sync(feed);\n"
        "const v1 = feed.turns.get('u1');\n"
        "v1.root.getBoundingClientRect = () => ({ top: -520, width: 700, height: 3400 });\n"
        "v1.userInputs[0].el.getBoundingClientRect = () => ({ top: -500, width: 640, height: 40 });\n"
        "v1.userInputs[1].el.getBoundingClientRect = () => ({ top: 2500, width: 640, height: 30 });\n"
        "feed.turns.get('u2').root.getBoundingClientRect = () => ({ top: 3600, width: 700, height: 300 });\n"
        "feed.scroller.pinned = false;\n"
        "nav.updateSpy();\n"
        "const anchorOnFirstInput = nav.activeIdx;\n"
        "const jumped = [];\n"
        "nav.items.forEach((item, i) => { item.flashEl.scrollIntoView = () => jumped.push(i); });\n"
        "nav.step(1);\n"
        "process.stdout.write(JSON.stringify({ anchorOnFirstInput, jumped }));"
    )
    assert out["anchorOnFirstInput"] == 0
    assert out["jumped"] == [1, 1]


def test_prompt_nav_keeps_explicit_jump_anchor_at_short_tail_until_scroll() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ PromptNavigator }} from '{_STATIC}prompt_nav.js';\n"
        "const root = new FakeEl('main');\n"
        "root.clientHeight = 600;\n"
        "root.scrollHeight = 5600;\n"
        "root.scrollTop = 5000;\n"
        "root.getBoundingClientRect = () => ({ top: 0, bottom: 600 });\n"
        "const feed = makeFeedView(FeedView, { activeAgent: () => 'main' }, root);\n"
        "const nav = new PromptNavigator(fakeDoc, root);\n"
        "feed.applyHistory([\n"
        "  { task_id: 'u1', kind: 'ingress', sender: 'user', specialist: 'main', session_id: 'sm', status: 'done', prompt: '第一问', first_seq: 1, last_seq: 1 },\n"
        "  { task_id: 'p1', kind: 'dispatch', sender: 'peer_reply', sender_specialist: 'coder', specialist: 'main', session_id: 'sm', status: 'done', prompt: '中间回包', first_seq: 2, last_seq: 2 },\n"
        "  { task_id: 'u2', kind: 'ingress', sender: 'user', specialist: 'main', session_id: 'sm', status: 'done', prompt: '第二问', first_seq: 3, last_seq: 3 },\n"
        "  { task_id: 'u3', kind: 'ingress', sender: 'user', specialist: 'main', session_id: 'sm', status: 'done', prompt: '底部第三问', first_seq: 5, last_seq: 5 },\n"
        "  { task_id: 'p2', kind: 'dispatch', sender: 'peer_reply', sender_specialist: 'coder', specialist: 'main', session_id: 'sm', status: 'done', prompt: '底部回包', first_seq: 6, last_seq: 6 },\n"
        "], []);\n"
        "nav.sync(feed);\n"
        "const tops = { u1: -800, p1: 140, u2: 220, u3: 340, p2: 470 };\n"
        "const applyRects = () => {\n"
        "  for (const e of [...nav.items, ...nav.peerItems]) {\n"
        "    const top = tops[e.view.key] ?? 900;\n"
        "    e.flashEl.getBoundingClientRect = () => ({ top, width: 640, height: 40 });\n"
        "  }\n"
        "};\n"
        "applyRects();\n"
        "feed.scroller.pinned = false;\n"
        "const stepJumps = [];\n"
        "nav.items.forEach((e, i) => { e.flashEl.scrollIntoView = () => stepJumps.push(i); });\n"
        "// 1. Jump to u2 (below 96px line because feed is already at max scroll).\n"
        "nav.jumpTo(1);\n"
        "// New callback arrives below; sync() triggers updateSpy().\n"
        "feed.applyHistory([{ task_id: 'p3', kind: 'dispatch', sender: 'peer_reply', sender_specialist: 'coder', specialist: 'main', session_id: 'sm', status: 'done', prompt: '新到的回包', first_seq: 8, last_seq: 8 }], [], { historicalOnly: true, preserveScroll: true });\n"
        "applyRects();\n"
        "nav.sync(feed);\n"
        "const anchorKeptAfterCallback = nav.activeIdx;\n"
        "stepJumps.length = 0;\n"
        "nav.step(1);\n"
        "const steppedForwardToU3 = nav.activeIdx;\n"
        "// 2. Expand callbacks and click the bottom peer callback at max scroll.\n"
        "nav.peerToggle.onclick();\n"
        "const peerBtnIdx = nav.peerItems.findIndex((e) => e.view.key === 'p2');\n"
        "nav.peerList.children[peerBtnIdx].onclick();\n"
        "feed.applyHistory([{ task_id: 'p4', kind: 'dispatch', sender: 'peer_reply', sender_specialist: 'coder', specialist: 'main', session_id: 'sm', status: 'done', prompt: '又一个回包', first_seq: 10, last_seq: 10 }], [], { historicalOnly: true, preserveScroll: true });\n"
        "applyRects();\n"
        "nav.sync(feed);\n"
        "const peerKeptAfterCallback = nav.peerItems[nav.activePeerIdx]?.view.key;\n"
        "const userAnchorAtU3 = nav.items[nav.activeIdx]?.view.key;\n"
        "// 3. User manually scrolls up: jump anchor clears, spy follows geometry.\n"
        "root.scrollTop = 4920;\n"
        "root.scrollTop = 4820;\n"
        "nav.updateSpy();\n"
        "const anchorAfterManualScroll = nav.items[nav.activeIdx]?.view.key;\n"
        "const peerClearedAfterScroll = nav.activePeerIdx;\n"
        "// 4. Bottom fallback when no entry has crossed the 96px line at all.\n"
        "const topsShort = { u1: 200, p1: 280, u2: 360, u3: 440, p2: 520, p3: 560, p4: 600 };\n"
        "Object.assign(tops, topsShort);\n"
        "applyRects();\n"
        "root.scrollTop = 5000;\n"
        "nav.updateSpy();\n"
        "const bottomFallbackUser = nav.activeIdx;\n"
        "const bottomFallbackPeer = nav.peerItems[nav.activePeerIdx]?.view.key;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  anchorKeptAfterCallback, stepJumps, steppedForwardToU3,\n"
        "  peerKeptAfterCallback, userAnchorAtU3, anchorAfterManualScroll,\n"
        "  peerClearedAfterScroll, bottomFallbackUser, bottomFallbackPeer,\n"
        "}));"
    )
    assert out["anchorKeptAfterCallback"] == 1
    assert out["stepJumps"] == [2, 2]
    assert out["steppedForwardToU3"] == 2
    assert out["peerKeptAfterCallback"] == "p2"
    assert out["userAnchorAtU3"] == "u3"
    assert out["anchorAfterManualScroll"] == "u1"
    assert out["peerClearedAfterScroll"] == -1
    assert out["bottomFallbackPeer"] == "p4"


def test_prompt_nav_pinned_follow_clears_jump_anchor_and_peer_highlight() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ PromptNavigator }} from '{_STATIC}prompt_nav.js';\n"
        "const root = new FakeEl('main');\n"
        "root.clientHeight = 600;\n"
        "root.scrollHeight = 1000;\n"
        "root.scrollTop = 400;\n"
        "root.getBoundingClientRect = () => ({ top: 0, bottom: 600 });\n"
        "const feed = makeFeedView(FeedView, { activeAgent: () => 'main' }, root);\n"
        "const nav = new PromptNavigator(fakeDoc, root);\n"
        "feed.applyHistory([\n"
        "  { task_id: 'u1', kind: 'ingress', sender: 'user', specialist: 'main', session_id: 'sm', status: 'done', prompt: '第一问', first_seq: 1, last_seq: 1 },\n"
        "  { task_id: 'p1', kind: 'dispatch', sender: 'peer_reply', sender_specialist: 'coder', specialist: 'main', session_id: 'sm', status: 'done', prompt: '回包一', first_seq: 2, last_seq: 2 },\n"
        "], []);\n"
        "nav.sync(feed);\n"
        "// Scenario 1: short thread, click #1 then user sends #2 while following.\n"
        "feed.scroller.pinned = false;\n"
        "nav.jumpTo(0);\n"
        "const activeAfterClickU1 = nav.activeIdx;\n"
        "feed.scroller.pinned = true;\n"
        "feed.applyHistory([{ task_id: 'u2', kind: 'ingress', sender: 'user', specialist: 'main', session_id: 'sm', status: 'done', prompt: '第二问', first_seq: 3, last_seq: 3 }], [], { historicalOnly: true });\n"
        "nav.sync(feed);\n"
        "const activeAfterSendU2 = nav.activeIdx;\n"
        "const countAfterSendU2 = nav.count.textContent;\n"
        "// Scenario 2: locate peer callback at bottom, then click the pill (re-pin).\n"
        "feed.scroller.pinned = false;\n"
        "nav.peerToggle.onclick();\n"
        "nav.peerList.children[0].onclick();\n"
        "const peerBeforePill = nav.activePeerIdx;\n"
        "feed.scroller.pinned = true;\n"
        "nav.updateSpy();\n"
        "const peerAfterPill = nav.activePeerIdx;\n"
        "const activeAfterPill = nav.activeIdx;\n"
        "const jumpClearedAfterPill = nav._jumpAnchor === null;\n"
        "process.stdout.write(JSON.stringify({\n"
        "  activeAfterClickU1, activeAfterSendU2, countAfterSendU2,\n"
        "  peerBeforePill, peerAfterPill, activeAfterPill, jumpClearedAfterPill,\n"
        "}));"
    )
    assert out["activeAfterClickU1"] == 0
    assert out["activeAfterSendU2"] == 1
    assert out["countAfterSendU2"] == "2"
    assert out["peerBeforePill"] == 0
    assert out["peerAfterPill"] == -1
    assert out["activeAfterPill"] == 1
    assert out["jumpClearedAfterPill"] is True
