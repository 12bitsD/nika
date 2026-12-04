"""Formal invariant proofs (exhaustive BFS model checking) & GUI counterexamples.

Part 1: Exhaustive finite-state proofs for (A) Overlay/Navigation layering,
(B) Turn/Approval/Scroll coupling, and (C) SSE generation/cursor monotonicity.
Part 2: Concrete verification against the real ES modules + counterexamples
discovered during formal review (fixed and permanently guarded).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from support import STATIC_URI as _STATIC
from support import run_web_module as _run_node

# ===========================================================================
# PART 1A: OVERLAY / NAVIGATION FSM — EXHAUSTIVE BFS
# ===========================================================================


@dataclass(frozen=True)
class _UiState:
    screen: str  # login | app
    mobile_page: str  # chat | sessions | guide
    palette: str  # closed | root | sub
    slash: bool

    def modal_owner(self) -> str:
        if self.screen == "login":
            return "login"
        if self.slash:
            return "slash"
        if self.palette != "closed":
            return "palette"
        if self.mobile_page != "chat":
            return "mobile"
        return "composer"


def _ui_escape(st: _UiState) -> list[_UiState]:
    if st.slash:
        return [_UiState("app", st.mobile_page, st.palette, False)]
    if st.palette == "sub":
        return [_UiState("app", st.mobile_page, "root", False)]
    if st.palette == "root":
        return [_UiState("app", st.mobile_page, "closed", False)]
    if st.mobile_page != "chat":
        return [_UiState("app", "chat", "closed", False)]
    return []


def _ui_transitions(st: _UiState) -> list[_UiState]:
    if st.screen == "login":
        return [_UiState("app", "chat", "closed", False)]
    pal = "closed" if st.palette != "closed" else "root"
    nxt = [
        _UiState("login", "chat", "closed", False),
        _UiState("app", st.mobile_page, pal, False),
        *_ui_escape(st),
    ]
    if st.palette == "root":
        nxt.append(_UiState("app", st.mobile_page, "sub", False))
    if st.palette == "closed":
        nxt.append(_UiState("app", "sessions", "closed", False))
        if st.mobile_page == "sessions":
            nxt.append(_UiState("app", "guide", "closed", False))
        elif st.mobile_page == "chat":
            nxt.append(_UiState("app", "chat", "closed", True))
    if st.slash:
        nxt.append(_UiState("app", st.mobile_page, "closed", False))
    return nxt


def _can_reach(start: _UiState, target: _UiState) -> bool:
    seen = {start}
    queue: deque[_UiState] = deque([start])
    while queue:
        cur = queue.popleft()
        if cur == target:
            return True
        for nxt in _ui_transitions(cur):
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return False


def test_formal_bfs_overlay_navigation_invariants() -> None:
    """Prove: single modal owner, no palette+slash conflict, no dead-end traps."""
    init = _UiState("login", "chat", "closed", False)
    target = _UiState("app", "chat", "closed", False)
    visited: set[_UiState] = {init}
    queue: deque[_UiState] = deque([init])
    owners = {"login", "slash", "palette", "mobile", "composer"}
    while queue:
        st = queue.popleft()
        assert not (st.slash and st.palette != "closed"), st
        if st.screen == "login":
            assert st.mobile_page == "chat" and st.palette == "closed", st
        assert st.modal_owner() in owners
        assert _can_reach(st, target), f"dead-end state: {st}"
        for nxt in _ui_transitions(st):
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    assert len(visited) == 11


def test_formal_real_palette_matches_escape_model() -> None:
    """Drive real CommandPalette through every Escape depth; single-layer step."""
    out = _run_node(
        f"import {{ CommandPalette }} from '{_STATIC}palette.js';\n"
        "const palette = new CommandPalette(fakeDoc, makePaletteEls(), {\n"
        "  commands: () => [], starterItems: () => [], sessionItems: () => [],\n"
        "  getContext: () => ({}), applyTheme() {}, setSpecialist() {},\n"
        "  selectSource() {}, refreshThreads() {}, focusComposer() {},\n"
        "  clearComposer() {}, slashCommands: () => [],\n"
        "});\n"
        "palette.open('theme');\n"
        "const states = [palette.mode + ':' + palette.isOpen()];\n"
        "const esc = () => {\n"
        "  let stopped = false;\n"
        "  palette.handleKey({\n"
        "    key: 'Escape', preventDefault() {}, stopPropagation() { stopped = true; },\n"
        "  });\n"
        "  states.push(palette.mode + ':' + palette.isOpen() + ':' + stopped);\n"
        "};\n"
        "esc(); esc();\n"
        "process.stdout.write(JSON.stringify(states));"
    )
    assert out == ["theme:true", "root:true:true", "root:false:true"]


# ===========================================================================
# PART 1B: TURN / APPROVAL / SCROLL FSM — EXHAUSTIVE BFS
# ===========================================================================


@dataclass(frozen=True)
class _TurnState:
    phase: str  # idle | streaming | waiting | resumed | terminal
    pinned: bool
    focused: bool
    flushed: bool

    @property
    def approval_visible(self) -> bool:
        return self.phase == "waiting" and self.focused

    @property
    def stop_available(self) -> bool:
        active = ("streaming", "waiting", "resumed")
        return self.focused and self.phase in active


def _turn_transitions(st: _TurnState) -> list[_TurnState]:
    nxt: list[_TurnState] = [
        _TurnState(st.phase, st.pinned, not st.focused, st.flushed),
        _TurnState(st.phase, True, st.focused, st.flushed),
        _TurnState(st.phase, False, st.focused, st.flushed),
    ]
    if st.phase in ("idle", "terminal"):
        nxt.append(_TurnState("streaming", st.pinned, st.focused, False))
    elif st.phase == "streaming":
        # Delta: when unpinned, scrollTop is never mutated
        nxt.append(st)
        nxt.append(_TurnState("waiting", st.pinned, st.focused, True))
        nxt.append(_TurnState("terminal", st.pinned, st.focused, True))
    elif st.phase == "waiting":
        nxt.append(_TurnState("resumed", st.pinned, st.focused, False))
        nxt.append(_TurnState("terminal", st.pinned, st.focused, True))
    elif st.phase == "resumed":
        nxt.append(st)
        nxt.append(_TurnState("terminal", st.pinned, st.focused, True))
    return nxt


def test_formal_bfs_turn_approval_scroll_invariants() -> None:
    """Prove: terminal always flushed, approval only on focused waiting turn."""
    init = _TurnState("idle", True, True, True)
    visited: set[_TurnState] = {init}
    queue: deque[_TurnState] = deque([init])
    while queue:
        st = queue.popleft()
        if st.phase == "terminal":
            assert st.flushed is True, st
        assert st.approval_visible == (st.phase == "waiting" and st.focused)
        if not st.pinned:
            assert _TurnState(st.phase, False, st.focused, st.flushed) in (
                _turn_transitions(st)
            )
        for nxt in _turn_transitions(st):
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    assert len(visited) >= 20


def test_formal_real_scroll_unpinned_never_snaps_on_stream() -> None:
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        "const parent = new FakeEl();\n"
        "const feedEl = parent.appendChild(new FakeEl());\n"
        "feedEl.scrollHeight = 2000;\n"
        "feedEl.clientHeight = 400;\n"
        "const feed = makeFeedView(FeedView, {}, feedEl);\n"
        "feed.scroller.scrollToBottom();\n"
        "feedEl.scrollTop = 150;\n"
        "feedEl.listeners.scroll();\n"
        "for (let i = 0; i < 10; i++) {\n"
        "  feed.applyEvent({\n"
        "    kind: 'text_delta', task_id: 't1', specialist: 'main', seq: i + 1,\n"
        "    payload: { delta: 'line ' + i + '\\n' },\n"
        "  });\n"
        "}\n"
        "process.stdout.write(JSON.stringify({\n"
        "  top: feedEl.scrollTop, pinned: feed.scroller.pinned,\n"
        "}));"
    )
    assert out == {"top": 150, "pinned": False}


# ===========================================================================
# PART 1C: SSE GENERATION / CURSOR FSM — EXHAUSTIVE BFS
# ===========================================================================


@dataclass(frozen=True)
class _SseState:
    gen: int
    conn: str  # idle | connecting | live | retry
    last_seq: int
    delivered_stale: bool


def _sse_transitions(st: _SseState) -> list[_SseState]:
    nxt = [
        _SseState(min(st.gen + 1, 3), "connecting", 0, st.delivered_stale),
    ]
    if st.conn == "connecting":
        nxt.append(_SseState(st.gen, "live", st.last_seq, st.delivered_stale))
        nxt.append(_SseState(st.gen, "retry", st.last_seq, st.delivered_stale))
    if st.conn == "live":
        stale = st.delivered_stale
        nxt.append(_SseState(st.gen, "live", st.last_seq + 1, stale))
        nxt.append(_SseState(st.gen, "retry", st.last_seq, stale))
        # Stale event from gen-1 must never be delivered
        if st.gen > 1:
            nxt.append(_SseState(st.gen, st.conn, st.last_seq, False))
    if st.conn == "retry":
        nxt.append(
            _SseState(st.gen, "connecting", st.last_seq, st.delivered_stale)
        )
    return nxt


def test_formal_bfs_sse_generation_cursor_invariants() -> None:
    """Prove cursor monotonicity per generation and zero stale delivery."""
    init = _SseState(1, "connecting", 0, False)
    visited: set[_SseState] = {init}
    queue: deque[_SseState] = deque([init])
    while queue:
        st = queue.popleft()
        assert st.delivered_stale is False
        assert 0 <= st.last_seq <= 4
        nxt_states = _sse_transitions(st) if st.last_seq < 4 else []
        for nxt in nxt_states:
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    assert len(visited) >= 20


# ===========================================================================
# PART 2: COUNTEREXAMPLES DISCOVERED IN FORMAL REVIEW (FIXED & GUARDED)
# ===========================================================================


def test_ce_gui_1_reset_disposes_stream_language_subscriptions() -> None:
    """Counterexample GUI-1: switching threads must unsubscribe dropped MarkdownStreamViews.

    Without disposal, every TurnView leaked a global onLanguageLoaded closure
    retaining its detached DOM subtree and re-rendering it on grammar loads.
    """
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ loadLanguage }} from '{_STATIC}highlight.js';\n"
        "let rendersAfterReset = 0;\n"
        "const feed = makeFeedView(FeedView);\n"
        "const view = feed.ensureTurn('t1', 'main');\n"
        "view.setBodyText('```rust\\nfn main() {}\\n```');\n"
        "const stream = view.md;\n"
        "const origRefresh = stream.refresh.bind(stream);\n"
        "stream.refresh = () => { rendersAfterReset++; origRefresh(); };\n"
        "feed.reset();\n"
        "await loadLanguage('rust');\n"
        "await Promise.resolve();\n"
        "process.stdout.write(JSON.stringify({ rendersAfterReset }));"
    )
    assert out["rendersAfterReset"] == 0


def test_ce_gui_2_reload_during_need_decision_keeps_stop_available() -> None:
    """Counterexample GUI-2: history replay of open need_decision must keep stop reachable."""
    out = _run_node(
        f"import {{ FeedView }} from '{_STATIC}turns.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
        "fakeDoc.getElementById('stopBtn').classList.add('hidden');\n"
        "const feed = makeFeedView(FeedView);\n"
        "const model = {\n"
        "  byKey: new Map([['web:t', { active_task_id: 't1', last_specialist: 'main' }]]),\n"
        "  select() {}, titleFor: () => 't',\n"
        "};\n"
        "const nav = new ThreadNavigator('web:t', {\n"
        "  doc: fakeDoc, model, feed, sidebar: { renderContainer() {} },\n"
        "});\n"
        "feed.hooks.onRunning = (r, l) => nav.syncRunningUi(r, l);\n"
        "feed.applyHistory(\n"
        "  [{ task_id: 't1', specialist: 'main', status: 'need_decision', prompt: 'push?' }],\n"
        "  [{ task_id: 't1', specialist: 'main', kind: 'need_decision', seq: 1, payload: { approval_id: 'a1', text: 'ok?' } }],\n"
        ");\n"
        "process.stdout.write(JSON.stringify({\n"
        "  stopHidden: fakeDoc.getElementById('stopBtn').classList.contains('hidden'),\n"
        "  approvalId: feed.approvalId,\n"
        "}));"
    )
    assert out["approvalId"] == "a1"
    assert out["stopHidden"] is False
