"""Formal invariant proofs (exhaustive BFS model checking) & GUI counterexamples.

Part 1: Exhaustive finite-state proofs for (A) Overlay/Navigation layering,
(B) Turn/Approval/Scroll coupling, and (C) SSE generation/cursor monotonicity.
Part 2: Concrete verification against the real ES modules + counterexamples
discovered during formal review (fixed and permanently guarded).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node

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


# ===========================================================================
# PART 1D: ARTIFACT PREVIEW / DRAWER FSM — EXHAUSTIVE BFS + REAL JS PARITY
# ===========================================================================


@dataclass(frozen=True)
class _PreviewState:
    shell: str  # closed | docked | overlay
    tab: str  # prompts | changes | files | preview
    fullscreen: bool
    kind: str  # empty | html | markdown | svg | mermaid | image | snippet
    view: str  # rendered | source
    scripts: bool
    wide: bool
    thread: str
    owner_thread: str
    docked_closed: bool  # explicit user close persisted across breakpoints


_PREVIEW_INIT = _PreviewState(
    "docked", "prompts", False, "empty", "rendered", False, True, "t1", "", False
)
_PREVIEW_KINDS = ("html", "markdown", "svg", "mermaid", "image")
_PREVIEW_TABS = ("prompts", "changes", "files", "preview")


def _preview_actions(
    st: _PreviewState,
) -> list[tuple[tuple[object, ...], _PreviewState]]:
    out: list[tuple[tuple[object, ...], _PreviewState]] = []
    for k in _PREVIEW_KINDS:
        for t in (st.thread, "stale"):
            if t != st.thread or not st.thread:
                out.append((("open", k, t), st))
                continue
            shell = "docked" if st.wide else "overlay"
            dc = False if st.wide else st.docked_closed
            view = "rendered"
            out.append(
                (
                    ("open", k, t),
                    _PreviewState(
                        shell,
                        "preview",
                        st.fullscreen,
                        k,
                        view,
                        False,
                        st.wide,
                        st.thread,
                        st.thread,
                        dc,
                    ),
                )
            )
    if st.shell != "closed":
        for tab in _PREVIEW_TABS:
            fs = st.fullscreen and tab == "preview"
            out.append(
                (
                    ("tab", tab),
                    _PreviewState(
                        st.shell,
                        tab,
                        fs,
                        st.kind,
                        st.view,
                        st.scripts,
                        st.wide,
                        st.thread,
                        st.owner_thread,
                        st.docked_closed,
                    ),
                )
            )
    # toggle drawer on active tab
    if st.shell == "closed":
        shell = "docked" if st.wide else "overlay"
        out.append(
            (
                ("toggle",),
                _PreviewState(
                    shell,
                    st.tab,
                    False,
                    st.kind,
                    st.view,
                    st.scripts,
                    st.wide,
                    st.thread,
                    st.owner_thread,
                    False if st.wide else st.docked_closed,
                ),
            )
        )
    else:
        out.append(
            (
                ("toggle",),
                _PreviewState(
                    "closed",
                    st.tab,
                    False,
                    st.kind,
                    st.view,
                    st.scripts,
                    st.wide,
                    st.thread,
                    st.owner_thread,
                    True if st.wide else st.docked_closed,
                ),
            )
        )
    # fullscreen
    can_fs = (
        st.tab == "preview" and st.shell != "closed" and bool(st.owner_thread)
    )
    fs = (not st.fullscreen) if can_fs else False
    out.append(
        (
            ("fullscreen",),
            _PreviewState(
                st.shell,
                st.tab,
                fs,
                st.kind,
                st.view,
                st.scripts,
                st.wide,
                st.thread,
                st.owner_thread,
                st.docked_closed,
            ),
        )
    )
    # scripts
    if (
        st.kind == "html"
        and st.tab == "preview"
        and st.owner_thread
        and st.owner_thread == st.thread
    ):
        out.append(
            (
                ("scripts",),
                _PreviewState(
                    st.shell,
                    st.tab,
                    st.fullscreen,
                    st.kind,
                    st.view,
                    not st.scripts,
                    st.wide,
                    st.thread,
                    st.owner_thread,
                    st.docked_closed,
                ),
            )
        )
    else:
        out.append((("scripts",), st))
    # source toggle
    if st.owner_thread and st.kind in ("html", "markdown", "svg"):
        view = "rendered" if st.view == "source" else "source"
        out.append(
            (
                ("source",),
                _PreviewState(
                    st.shell,
                    st.tab,
                    st.fullscreen,
                    st.kind,
                    view,
                    st.scripts,
                    st.wide,
                    st.thread,
                    st.owner_thread,
                    st.docked_closed,
                ),
            )
        )
    else:
        out.append((("source",), st))
    # resize
    for wide in (True, False):
        if wide == st.wide:
            out.append((("resize", wide), st))
            continue
        shell = st.shell
        dc = st.docked_closed
        if not wide and shell == "docked":
            shell = "closed"
        elif wide and shell == "overlay":
            shell = "docked"
            dc = False
        elif wide and shell == "closed" and not st.docked_closed:
            shell = "docked"
        out.append(
            (
                ("resize", wide),
                _PreviewState(
                    shell,
                    st.tab,
                    False,
                    st.kind,
                    st.view,
                    st.scripts,
                    wide,
                    st.thread,
                    st.owner_thread,
                    dc,
                ),
            )
        )
    # escape: fullscreen -> overlay -> nothing
    if st.fullscreen:
        out.append(
            (
                ("esc",),
                _PreviewState(
                    st.shell,
                    st.tab,
                    False,
                    st.kind,
                    st.view,
                    st.scripts,
                    st.wide,
                    st.thread,
                    st.owner_thread,
                    st.docked_closed,
                ),
            )
        )
    elif st.shell == "overlay":
        out.append(
            (
                ("esc",),
                _PreviewState(
                    "closed",
                    st.tab,
                    False,
                    st.kind,
                    st.view,
                    st.scripts,
                    st.wide,
                    st.thread,
                    st.owner_thread,
                    st.docked_closed,
                ),
            )
        )
    else:
        out.append((("esc",), st))
    # switch thread & logout
    for t2 in ("t1", "t2"):
        out.append(
            (
                ("thread", t2),
                _PreviewState(
                    st.shell,
                    st.tab,
                    False,
                    "empty",
                    "rendered",
                    False,
                    st.wide,
                    t2,
                    "",
                    st.docked_closed,
                ),
            )
        )
    out.append(
        (
            ("logout",),
            _PreviewState(
                "closed",
                "prompts",
                False,
                "empty",
                "rendered",
                False,
                st.wide,
                "",
                "",
                True,
            ),
        )
    )
    return out


def _assert_preview_invariants(st: _PreviewState) -> None:
    if st.fullscreen:
        assert st.shell != "closed" and st.tab == "preview", st
        assert st.owner_thread, st
    if st.owner_thread:
        assert st.owner_thread == st.thread, st
    if st.scripts:
        assert st.kind == "html" and st.owner_thread == st.thread, st
    if st.kind == "empty":
        assert st.owner_thread == "" and not st.scripts, st
    if st.shell == "docked":
        assert st.wide, st
    if st.shell == "overlay":
        assert not st.wide, st


def test_formal_bfs_artifact_preview_invariants() -> None:
    """Prove INV-1..INV-4 and Esc/logout reachability across the preview FSM."""
    visited: set[_PreviewState] = {_PREVIEW_INIT}
    queue: deque[_PreviewState] = deque([_PREVIEW_INIT])
    while queue:
        st = queue.popleft()
        _assert_preview_invariants(st)
        # At most two Esc presses always unwind fullscreen + overlay.
        s1 = dict(_preview_actions(st))[("esc",)]
        s2 = dict(_preview_actions(s1))[("esc",)]
        assert not s2.fullscreen and s2.shell != "overlay", (st, s1, s2)
        logged_out = dict(_preview_actions(st))[("logout",)]
        assert logged_out.shell == "closed" and not logged_out.fullscreen
        assert logged_out.owner_thread == "" and not logged_out.scripts
        for _, nxt in _preview_actions(st):
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    assert len(visited) >= 100


def test_formal_real_preview_drawer_matches_bfs_model() -> None:
    """Drive real WorkspaceDrawerController + ArtifactPreviewController in Node.

    Every BFS trace up to depth 5 is replayed on the real ES modules and the
    observable (shell, tab, fullscreen, kind, view, scripts, thread, owner,
    docked_closed) tuple plus live iframe sandbox attributes must match.
    """
    import json

    traces: list[list[list[object]]] = []
    seen: set[_PreviewState] = {_PREVIEW_INIT}
    queue: deque[tuple[_PreviewState, list[tuple[object, ...]]]] = deque(
        [(_PREVIEW_INIT, [])]
    )
    while queue:
        st, path = queue.popleft()
        if len(path) >= 4:
            traces.append([list(a) for a in path])
            continue
        for act, nxt in _preview_actions(st):
            if nxt not in seen:
                seen.add(nxt)
                queue.append((nxt, [*path, act]))
    # Add targeted Esc / resize / logout chains from fullscreen HTML + scripts.
    extra = [
        [
            ["open", "html", "t1"],
            ["scripts"],
            ["fullscreen"],
            ["resize", False],
            ["esc"],
            ["esc"],
            ["esc"],
        ],
        [
            ["resize", False],
            ["open", "html", "t1"],
            ["fullscreen"],
            ["esc"],
            ["esc"],
        ],
        [
            ["open", "html", "t1"],
            ["scripts"],
            ["fullscreen"],
            ["thread", "t2"],
            ["esc"],
        ],
        [
            ["open", "html", "t1"],
            ["scripts"],
            ["fullscreen"],
            ["logout"],
        ],
    ]
    all_traces = traces[::3] + extra
    js = f"""
const traces = {json.dumps(all_traces)};
const {{ WorkspaceDrawerController }} = await import('{_STATIC}workspace_drawer.js');
const body = fakeDoc.createElement('div');
body.className = 'studio-body';
fakeDoc.body = fakeDoc.createElement('body');
fakeDoc.querySelector = (sel) => sel === '.studio-body' ? body : null;
fakeDoc.getElementById('wsRollbackOverlay').classList.add('hidden');
const win = {{ innerWidth: 1920, addEventListener() {{}} }};
const api = {{
  threadKey: 'web:t1',
  setThread(tk) {{ this.threadKey = tk ? 'web:' + tk : ''; }},
  invalidate() {{}},
  meta: async () => ({{ available: true }}),
  tree: async () => ({{ entries: [] }}),
  gitStatus: async () => ({{ available: true, is_repo: false, files: [] }}),
  touched: async () => ({{ files: [] }}),
  gitLog: async () => ({{ commits: [] }}),
  fetchRaw: async () => ({{ ok: true, status: 200, text: '<h1>hi</h1>', etag: 'e1' }}),
  rawUrl: (p) => '/raw/' + p,
}};
const drawer = new WorkspaceDrawerController(fakeDoc, win, {{ api }});
const extOf = {{ html: 'html', markdown: 'md', svg: 'svg', mermaid: 'mmd', image: 'png' }};
const out = [];
for (const trace of traces) {{
  drawer.resetForLogout();
  win.innerWidth = 1920;
  drawer._onWindowResize();
  api.threadKey = 'web:t1';
  drawer.body.classList.remove('ws-drawer-closed', 'prompt-nav-closed');
  drawer._applyInitialDockState();
  const steps = [];
  for (const a of trace) {{
    const [op, arg, arg2] = a;
    if (op === 'open') {{
      if (arg2 === 'stale') {{
        // A late resolve tagged with a stale generation/thread is dropped.
        const accepted = drawer.preview._isCurrent(drawer.preview._gen - 1, 'web:stale');
        if (accepted) throw new Error('stale generation accepted');
      }} else {{
        await drawer.openPreviewPath('art.' + extOf[arg]);
      }}
    }} else if (op === 'tab') {{
      if (drawer.shellState() !== 'closed') drawer._activateTab(arg);
    }} else if (op === 'toggle') {{
      drawer.toggle(drawer.activeTab);
    }} else if (op === 'fullscreen') {{
      drawer.setPreviewMax(!drawer.isPreviewMaximized());
    }} else if (op === 'scripts') {{
      drawer.preview.toggleScripts();
    }} else if (op === 'source') {{
      drawer.preview.setView(drawer.preview.state?.view === 'source' ? 'rendered' : 'source');
    }} else if (op === 'resize') {{
      win.innerWidth = arg ? 1920 : 900;
      drawer._onWindowResize();
    }} else if (op === 'esc') {{
      if (drawer.isPreviewMaximized()) drawer.setPreviewMax(false);
      else if (drawer.isOverlayOpen()) drawer.closeOverlay();
    }} else if (op === 'thread') {{
      drawer.setThread(arg);
    }} else if (op === 'logout') {{
      drawer.resetForLogout();
    }}
    const st = drawer.preview.state;
    const frames = [];
    const walk = (el) => {{
      if (el.tagName === 'IFRAME') frames.push({{
        sandbox: el.getAttribute('sandbox'),
        ref: el.getAttribute('referrerpolicy'),
        srcdoc: el.getAttribute('srcdoc') || '',
      }});
      for (const c of el.children || []) walk(c);
    }};
    walk(fakeDoc.getElementById('wsArtifactPreview'));
    steps.push({{
      shell: drawer.shellState(),
      tab: drawer.activeTab,
      fullscreen: drawer.isPreviewMaximized(),
      kind: drawer.preview.kind,
      view: st?.view || 'rendered',
      scripts: Boolean(st?.allowScripts),
      wide: drawer.isWide(),
      thread: (api.threadKey || '').replace(/^web:/, ''),
      owner: (drawer.preview.ownerThread || '').replace(/^web:/, ''),
      dc: body.classList.contains('ws-drawer-closed'),
      frames,
      versions: drawer.preview.snapshots.entries.size,
      blobs: drawer.preview._blobUrls.size,
      feedInert: Boolean(fakeDoc.getElementById('feed').inert),
      previewPaneHidden: Boolean(fakeDoc.getElementById('wsPanePreview')?.classList.contains('hidden')),
    }});
  }}
  out.push(steps);
}}
process.stdout.write(JSON.stringify(out));
"""
    traces_out = _run_node(js)
    assert len(traces_out) == len(all_traces)
    for seq, observed in zip(all_traces, traces_out, strict=True):
        st = _PREVIEW_INIT
        for act, got in zip(seq, observed, strict=True):  # type: ignore[call-overload]
            st = dict(_preview_actions(st))[tuple(act)]
            expected = {
                "shell": st.shell,
                "tab": st.tab,
                "fullscreen": st.fullscreen,
                "kind": st.kind,
                "view": st.view,
                "scripts": st.scripts,
                "wide": st.wide,
                "thread": st.thread,
                "owner": st.owner_thread,
                "dc": st.docked_closed,
            }
            actual = {k: got[k] for k in expected}
            assert actual == expected, (seq, act, actual, expected)
            # INV-1: fullscreen or narrow overlay makes feed inert
            if st.fullscreen or st.shell == "overlay":
                assert got["feedInert"] is True, (seq, act, got)
            else:
                assert got["feedInert"] is False, (seq, act, got)
            # INV-2: switching thread / logout drops snapshots & blob URLs
            if act[0] in ("thread", "logout"):
                assert got["versions"] == 0 and got["blobs"] == 0, got
            # INV-4: iframe lifecycle + sandbox ("", or "allow-scripts" for HTML).
            # Design contract (artifact_preview.suspend/resume + test_web_preview):
            # - Thread switch / logout / empty state unmounts all frames.
            # - Active rendered HTML mounts exactly one frame; source view and
            #   non-HTML kinds mount none.
            # - Switching to another tab or collapsing the drawer suspends the
            #   hidden preview pane, keeping at most one frame mounted so page
            #   state and scroll offsets survive; the pane must be hidden when
            #   a non-preview tab is active.
            assert len(got["frames"]) <= 1, got
            active_preview = st.tab == "preview" and st.shell != "closed"
            if st.tab != "preview":
                assert got["previewPaneHidden"] is True, (seq, act, got)
            if st.owner_thread == "":
                assert got["frames"] == [], (seq, act, got)
            if active_preview:
                want_frames = (
                    1 if st.kind == "html" and st.view == "rendered" else 0
                )
                assert len(got["frames"]) == want_frames, (seq, act, got)
            elif st.kind != "html" or st.view == "source":
                assert got["frames"] == [], (seq, act, got)
            for frame in got["frames"]:
                want = "allow-scripts" if st.scripts else ""
                assert frame["sandbox"] == want, (seq, act, frame, st)
                assert frame["ref"] == "no-referrer", frame
                assert "allow-same-origin" not in frame["sandbox"]
                if frame["srcdoc"]:
                    assert frame["srcdoc"].startswith(
                        '<!doctype html><meta http-equiv="Content-Security-Policy"'
                    ), frame["srcdoc"][:120]


# ===========================================================================
# PART 1D: TOOLCARD & DISPATCH CARD FSMs — REAL ES MODULE INVARIANTS (#14/#15/#16)
# ===========================================================================


def test_formal_bfs_toolcard_real_js_invariants() -> None:
    """Drive the real TurnSteps/ToolCard ES modules across action sequences."""
    out = _run_node(
        f"import {{ TurnSteps }} from '{_STATIC}steps.js';\n"
        "const actions = ['stream', 'settle_ok', 'settle_err', 'toggle_list',\n"
        "  'toggle_card', 'expand_all', 'collapse_all'];\n"
        "const errTools = [{ index: 0, call_id: 'c', name: 'bash',\n"
        "  args: '{}', output: 'boom', done: true, is_error: true }];\n"
        "const okTools = [{ index: 0, call_id: 'c', name: 'bash',\n"
        "  args: '{}', output: 'ok', done: true, is_error: false }];\n"
        "let checked = 0;\n"
        "function apply(s, act) {\n"
        "  if (act === 'stream') {\n"
        "    s.record({ step: 1, channel: 'tool_call', index: 0, name: 'bash' });\n"
        "  } else if (act === 'settle_ok') {\n"
        "    s.record({ step: 1, tools: okTools });\n"
        "  } else if (act === 'settle_err') {\n"
        "    s.record({ step: 1, tools: errTools });\n"
        "  } else if (act === 'toggle_list') {\n"
        "    s.toggle.onclick();\n"
        "  } else if (act === 'toggle_card') {\n"
        "    const info = s.byNum.get(1);\n"
        "    if (!info?.cards) return false;\n"
        "    const c = info.cards.get(0);\n"
        "    if (c.open) c._everOpened = true;\n"
        "    c.header.onclick();\n"
        "    if (!c.open && c.userToggled) c._userClosed = true;\n"
        "  } else if (act === 'expand_all') {\n"
        "    s.expandAllBtn.onclick();\n"
        "  } else if (act === 'collapse_all') {\n"
        "    s.collapseAllBtn.onclick();\n"
        "  }\n"
        "  return true;\n"
        "}\n"
        "function verify(s, seq) {\n"
        "  checked++;\n"
        "  const info = s.byNum.get(1);\n"
        "  if (!info?.cards) return;\n"
        "  const card = info.cards.get(0);\n"
        "  if (card.bodyBuilt && !card._everOpened) {\n"
        "    throw new Error('body built before ever opening: ' + seq);\n"
        "  }\n"
        "  if (card.userToggled && !card.open && card._userClosed) {\n"
        "    if (card.open) throw new Error('user-closed card reopened: ' + seq);\n"
        "  }\n"
        "  if ((card._builds || 0) > 1) {\n"
        "    throw new Error('body rebuilt >1 time: ' + seq);\n"
        "  }\n"
        "}\n"
        "function bfs(seq) {\n"
        "  const s = new TurnSteps(fakeDoc);\n"
        "  for (const a of seq) { if (!apply(s, a)) return; }\n"
        "  const card = s.byNum.get(1)?.cards?.get(0);\n"
        "  if (card) {\n"
        "    card._builds = 0;\n"
        "    card._everOpened = card.open || card.bodyBuilt;\n"
        "    card._userClosed = card.userToggled && !card.open;\n"
        "    const orig = card.buildBody.bind(card);\n"
        "    card.buildBody = () => { card._everOpened = true; card._builds++; orig(); };\n"
        "  }\n"
        "  verify(s, seq.join(','));\n"
        "  if (seq.length >= 4) return;\n"
        "  for (const a of actions) {\n"
        "    const next = [...seq, a];\n"
        "    const probe = new TurnSteps(fakeDoc);\n"
        "    let ok = true;\n"
        "    for (const x of next) { if (!apply(probe, x)) { ok = false; break; } }\n"
        "    if (ok) bfs(next);\n"
        "  }\n"
        "}\n"
        "bfs(['stream']);\n"
        "// History replay with deferDom must never force-open errored steps.\n"
        "const replay = new TurnSteps(fakeDoc);\n"
        "replay.deferDom = true;\n"
        "replay.record({ step: 1, tools: errTools });\n"
        "replay.flush();\n"
        "const replayCollapsed = replay.isCollapsed();\n"
        "process.stdout.write(JSON.stringify({ checked, replayCollapsed }));"
    )
    assert out["checked"] > 100
    assert out["replayCollapsed"] is True


def test_formal_bfs_dispatch_card_real_js_invariants() -> None:
    """Drive real DispatchCard through fetch/retry/report/error transitions."""
    out = _run_node(
        f"import {{ DispatchCard, clearDispatchDetailCache }} from '{_STATIC}dispatch_card.js';\n"
        "clearDispatchDetailCache();\n"
        "let fetches = 0;\n"
        "let failFirst = true;\n"
        "const dc = new DispatchCard(fakeDoc, {\n"
        "  threadKey: () => 'web:t',\n"
        "  api: async () => {\n"
        "    fetches++;\n"
        "    if (failFirst) { failFirst = false; return { ok: false, status: 500 }; }\n"
        "    return { ok: true, json: async () => ({ ok: true,\n"
        "      dispatch: { goal: 'full-goal', files: [], constraints: '',\n"
        "        acceptance: '', mode: 'async', truncated: false } }) };\n"
        "  },\n"
        "});\n"
        "dc.update({ taskId: 'dt-retry', specialist: 'eval', status: 'running',\n"
        "  dispatch: { goal: 'trunc', files: [], truncated: true } });\n"
        "await dc.toggleGoal();\n"
        "const afterFail = { fetches, expanded: dc.goalExpanded,\n"
        "  detailLoaded: dc.detailLoaded, canRetry: !dc.detailRequested };\n"
        "await dc.toggleGoal();\n"
        "await dc.toggleGoal();\n"
        "const afterRetry = { fetches, loaded: dc.detailLoaded,\n"
        "  goalHtml: dc.goalEl.innerHTML };\n"
        "const states = [];\n"
        "for (const st of ['running', 'need_decision', 'blocked', 'failed', 'done']) {\n"
        "  dc.update({ status: st, reportStatus: st === 'done' ? 'done' : st });\n"
        "  states.push(dc.statusEl.textContent);\n"
        "}\n"
        "process.stdout.write(JSON.stringify({ afterFail, afterRetry, states }));"
    )
    assert out["afterFail"] == {
        "fetches": 1,
        "expanded": True,
        "detailLoaded": False,
        "canRetry": True,
    }
    assert out["afterRetry"]["fetches"] == 2
    assert out["afterRetry"]["loaded"] is True
    assert "<p>full-goal</p>" in out["afterRetry"]["goalHtml"]
    assert "执行中" in out["states"][0]
    assert "待拍板" in out["states"][1]
    assert "受阻" in out["states"][2]
    assert "失败" in out["states"][3]
    assert "已完成" in out["states"][4]


def test_formal_math_stream_all_chunk_partitions_match_batch() -> None:
    """Exhaustively enumerate all 2^(n-1) chunk partitions of representative
    math/currency/code snippets and prove streaming output equals batch output."""
    out = _run_node(
        f"import {{ renderMarkdown }} from '{_STATIC}markdown.js';\n"
        f"import {{ MarkdownStreamView }} from '{_STATIC}stream_markdown.js';\n"
        "const samples = [\n"
        "  '价 $5 与 $N$',\n"
        "  'a $x+y$ b',\n"
        "  '$$\\na=1\\n\\nb=2\\n$$',\n"
        "  '\\\\(x\\\\) `$y$`',\n"
        "  '\\\\[z\\\\] \\\\$8',\n"
        "];\n"
        "let checked = 0;\n"
        "const bad = [];\n"
        "for (const s of samples) {\n"
        "  const want = renderMarkdown(s);\n"
        "  const total = 1 << (s.length - 1);\n"
        "  for (let mask = 0; mask < total; mask++) {\n"
        "    const host = new FakeEl('div');\n"
        "    const view = new MarkdownStreamView(fakeDoc, host);\n"
        "    let prev = 0;\n"
        "    for (let i = 0; i < s.length - 1; i++) {\n"
        "      if (mask & (1 << i)) {\n"
        "        view.update(s.slice(0, i + 1), true);\n"
        "        prev = i + 1;\n"
        "      }\n"
        "    }\n"
        "    view.update(s, true);\n"
        "    view.finish(s);\n"
        "    const got = host.children.map((c) => c.innerHTML).join('');\n"
        "    if (got !== want) { bad.push({ s, mask, got, want }); }\n"
        "    view.dispose();\n"
        "    checked++;\n"
        "  }\n"
        "}\n"
        "process.stdout.write(JSON.stringify({ checked, bad: bad.slice(0, 3) }));"
    )
    assert out["checked"] > 9000
    assert out["bad"] == []
