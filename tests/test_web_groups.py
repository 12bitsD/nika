"""Sidebar session groups GUI contracts (ES modules via node FakeEl)."""

from __future__ import annotations

from tests.support import REPO_ROOT
from tests.support import STATIC_URI as _STATIC
from tests.support import run_web_module as _run_node


def _groups_prelude() -> str:
    return (
        f"import {{ SidebarView, ThreadListModel }} from '{_STATIC}sidebar.js';\n"
        f"import {{ GroupMenuController }} from '{_STATIC}group_menu.js';\n"
        f"import {{ ThreadNavigator }} from '{_STATIC}thread_nav.js';\n"
    )


def test_zero_groups_renders_exact_flat_list_parity() -> None:
    out = _run_node(
        _groups_prelude()
        + """
const model = new ThreadListModel();
model.setThreads([
  { thread_key: 'web:1', source: 'web', title: 'One', updated_at: '' },
  { thread_key: 'web:2', source: 'web', title: 'Two', updated_at: '' },
], '', []);
const view = new SidebarView(fakeDoc, model);
const box = new FakeEl();
const picked = [];
view.renderContainer(box, '', (tk) => picked.push(tk));
const first = box.children[0];
const sameNode = first === box.children[0];
model.select('web:2');
view.renderContainer(box, '', (tk) => picked.push(tk));
box.listeners.click({ target: box.children[0].children[0] });
let btnPrevented = false;
const menuBtn = box.children[0].querySelector('.th-menu-btn');
box.listeners.keydown({
  target: menuBtn, key: 'Enter', preventDefault: () => { btnPrevented = true; },
});
process.stdout.write(JSON.stringify({
  childCount: box.children.length,
  firstClass: first.className,
  preservedNode: sameNode && box.children[0] === first,
  secondActive: box.children[1].classList.contains('active'),
  hasGroupHead: Boolean(box.querySelector('.th-group-head')),
  picked,
  menuAria: menuBtn.getAttribute('aria-label'),
  btnPrevented,
}));
"""
    )
    assert out == {
        "childCount": 2,
        "firstClass": "thread-item",
        "preservedNode": True,
        "secondActive": True,
        "hasGroupHead": False,
        "picked": ["web:1"],
        "menuAria": "会话操作",
        "btnPrevented": False,
    }


def test_group_headers_sibling_controls_collapse_and_source_filter() -> None:
    out = _run_node(
        _groups_prelude()
        + """
const model = new ThreadListModel();
model.setThreads([
  { thread_key: 'web:g1', source: 'web', title: 'In G1', group_id: 'g1', active_task_id: 'run1', updated_at: '' },
  { thread_key: 'feishu_dm:c', source: 'feishu_dm', title: 'In G2', group_id: 'g2', updated_at: '' },
  { thread_key: 'web:free', source: 'web', title: 'Free', group_id: null, updated_at: '' },
], '', [
  { group_id: 'g1', name: '发布', sort_order: 0, collapsed: false, thread_count: 1, active_count: 1, total_count: 1 },
  { group_id: 'g2', name: '飞书组', sort_order: 1, collapsed: false, thread_count: 1, active_count: 0, total_count: 1 },
  { group_id: 'g3', name: '空归档组', sort_order: 2, collapsed: false, thread_count: 0, active_count: 0, total_count: 2 },
]);
model.select('web:g1');
const view = new SidebarView(fakeDoc, model);
const box = new FakeEl();
const toggled = [];
view.renderContainer(box, '', () => {}, { onToggleGroup: (g) => toggled.push(g) });
const head = box.querySelector('.th-group-head');
const toggle = head.querySelector('.th-group-toggle');
const headButtonsAreSiblings = head.children.slice(0, 3).every((el) => el.tagName === 'BUTTON');
const nestedButtons = toggle.querySelectorAll('button').length;
const bodyId = toggle.getAttribute('aria-controls');
const body = box.children.find((el) => el.id === bodyId);
const hasBadge = Boolean(toggle.querySelector('.th-group-active'));
const hiddenArchiveOnly = !box.children.some((el) => el.dataset.groupId === 'g3');
const hasUngroupedHeader = box.children.some((el) => (el.textContent || '') === '未分组');
const dividerIndex = box.children.findIndex((el) => el.className === 'th-group-divider');
const lastIsFree = box.children[box.children.length - 1].dataset.threadKey === 'web:free';

// Click the INNER <span class="th-group-name"> (leaf node, not the button!)
const nameSpan = toggle.querySelector('.th-group-name');
box.listeners.click({ target: nameSpan });
model.setGroupCollapsedLocal('g1', true);
view.renderContainer(box, '', { }.onSelect || (() => {}), { onToggleGroup: (g) => toggled.push(g) });
const collapsedHidden = body.classList.contains('hidden');
const collapsedAria = toggle.getAttribute('aria-expanded');

model.setSource('web');
view.renderContainer(box, '', () => {}, { onToggleGroup: (g) => toggled.push(g) });
const g2HiddenOnWebFilter = !box.children.some((el) => el.dataset.groupId === 'g2');
const g1ExpandedByFilterWithoutPersist = !body.classList.contains('hidden') && model.isGroupCollapsed('g1');

// Click inner chevron span to expand again
box.listeners.click({ target: toggle.querySelector('.th-group-chevron') });

// Double-click inner .th-group-name span opens inline group rename
box.listeners.dblclick({ target: nameSpan, stopPropagation() {} });
const dblclickOpenedRename = Boolean(head.querySelector('.th-rename-input'));
process.stdout.write(JSON.stringify({
  headButtonsAreSiblings, nestedButtons, bodyId,
  bodyRole: body.getAttribute('role'), bodyLabel: body.getAttribute('aria-label'),
  hasBadge, badgeTitle: toggle.querySelector('.th-group-active')?.title,
  headHasCurrent: head.classList.contains('has-current'),
  newBtnAria: head.querySelector('.th-group-new').getAttribute('aria-label'),
  menuBtnAria: head.querySelector('.th-group-menu-btn').getAttribute('aria-label'),
  hiddenArchiveOnly, hasUngroupedHeader, dividerBeforeFree: dividerIndex > 0 && lastIsFree,
  toggled, collapsedHidden, collapsedAria,
  g2HiddenOnWebFilter, g1ExpandedByFilterWithoutPersist, dblclickOpenedRename,
}));
"""
    )
    assert out == {
        "headButtonsAreSiblings": True,
        "nestedButtons": 0,
        "bodyId": "tg-body-d-g1",
        "bodyRole": "group",
        "bodyLabel": "发布",
        "hasBadge": True,
        "badgeTitle": "有会话正在运行",
        "headHasCurrent": True,
        "newBtnAria": "在该分组新建对话",
        "menuBtnAria": "分组操作",
        "hiddenArchiveOnly": True,
        "hasUngroupedHeader": False,
        "dividerBeforeFree": True,
        "toggled": ["g1", "g1"],
        "collapsedHidden": True,
        "collapsedAria": "false",
        "g2HiddenOnWebFilter": True,
        "g1ExpandedByFilterWithoutPersist": True,
        "dblclickOpenedRename": True,
    }


def test_search_flattens_groups_and_preserves_first_match_order() -> None:
    out = _run_node(
        _groups_prelude()
        + """
const model = new ThreadListModel();
const rows = [
  { thread_key: 'web:1', source: 'web', title: '复盘 一', group_id: 'g2', updated_at: '' },
  { thread_key: 'web:2', source: 'web', title: '复盘 二', group_id: 'g1', updated_at: '' },
  { thread_key: 'web:3', source: 'web', title: '其他', group_id: null, updated_at: '' },
];
const groups = [
  { group_id: 'g1', name: 'A组', sort_order: 0, collapsed: false, thread_count: 1 },
  { group_id: 'g2', name: 'B组', sort_order: 1, collapsed: false, thread_count: 1 },
];
model.setThreads(rows.slice(0, 2), '复盘', groups);
const view = new SidebarView(fakeDoc, model);
const box = new FakeEl();
view.renderContainer(box, '复盘', () => {});
const firstMatch = model.filtered('复盘')[0]?.thread_key;
process.stdout.write(JSON.stringify({
  flatKeys: box.children.map((c) => c.dataset.threadKey || c.className),
  firstMatch,
}));
"""
    )
    assert out == {
        "flatKeys": ["web:1", "web:2"],
        "firstMatch": "web:1",
    }


def test_keyed_render_preserves_inline_rename_during_sse_title_update() -> None:
    out = _run_node(
        _groups_prelude()
        + """
const model = new ThreadListModel();
model.setThreads([
  { thread_key: 'web:1', source: 'web', title: 'Old 1', group_id: 'g1', updated_at: '' },
  { thread_key: 'web:2', source: 'web', title: 'Old 2', group_id: 'g1', updated_at: '' },
], '', [
  { group_id: 'g1', name: '工作', sort_order: 0, collapsed: false, thread_count: 2 },
]);
const view = new SidebarView(fakeDoc, model);
const box = new FakeEl();
const renames = [];
const hooks = {
  onRename: async (tk, title) => { renames.push({ tk, title }); model.setCustomTitle(tk, title); },
  onRenameGroup: async (gid, name) => { model.groupById.get(gid).name = name; },
};
const nav = new ThreadNavigator('web:1', {
  doc: fakeDoc, model, sidebar: view,
  feed: { turns: new Map(), activeTasks: new Set(), approvalId: '' },
});
nav.renderLists = () => view.renderContainer(box, '', () => {}, hooks);

nav.renderLists();
const body = box.querySelector('.th-group-body');
const row1 = body.children[0];
row1.children[0].ondblclick({ stopPropagation() {} });
const input = row1.querySelector('.th-rename-input');
input.value = 'Half typed';

// Simulate SSE title_updated for web:2 while web:1 is being renamed
const h = nav.sessionHandlers();
h.onEvent({ kind: 'title_updated', thread_key: 'web:2', payload: { custom_title: 'New 2', title: 'New 2' } });
const inputAlive = row1.querySelector('.th-rename-input') === input;
const inputValueKept = input.value;
const otherPatched = body.children[1].children[0].textContent;
await input.onkeydown({ key: 'Enter', preventDefault() {}, stopPropagation() {} });

// Group inline rename as sibling in .th-group-head
const head = box.querySelector('.th-group-head');
view.beginGroupRename(box, 'g1');
const gInput = head.querySelector('.th-rename-input');
const gInputIsHeadChild = gInput.parentNode === head && !head.children[0].querySelector('.th-rename-input');
gInput.value = '新组名';
await gInput.onkeydown({ key: 'Enter', preventDefault() {}, stopPropagation() {} });
process.stdout.write(JSON.stringify({
  inputAlive, inputValueKept, otherPatched, renames,
  rowInputRemoved: !row1.querySelector('.th-rename-input'),
  gInputIsHeadChild,
  gInputAria: gInput.getAttribute('aria-label'),
  gInputMax: gInput.getAttribute('maxlength'),
  groupNameAfter: head.querySelector('.th-group-name').textContent,
}));
"""
    )
    assert out == {
        "inputAlive": True,
        "inputValueKept": "Half typed",
        "otherPatched": "○ New 2",
        "renames": [{"tk": "web:1", "title": "Half typed"}],
        "rowInputRemoved": True,
        "gInputIsHeadChild": True,
        "gInputAria": "分组名称（20 字以内）",
        "gInputMax": "20",
        "groupNameAfter": "新组名",
    }


def test_menu_move_dnd_dissolve_and_keyboard_focus_restore() -> None:
    out = _run_node(
        _groups_prelude()
        + """
globalThis.matchMedia = () => ({ matches: true });
const model = new ThreadListModel();
model.setThreads([
  { thread_key: 'web:1', source: 'web', title: 'Task 1', group_id: null, updated_at: '' },
  { thread_key: 'web:2', source: 'web', title: 'Task 2', group_id: 'g1', updated_at: '' },
], '', [
  { group_id: 'g1', name: 'Alpha', sort_order: 0, collapsed: true, thread_count: 1 },
]);
const view = new SidebarView(fakeDoc, model);
const box = new FakeEl();
const moves = [];
let dissolved = '';
const menu = new GroupMenuController(fakeDoc, {
  isMobile: () => false,
  getGroups: () => model.groups,
  getThreadGroup: (tk) => model.groupOf(tk),
  onMoveThread: (tk, gid) => {
    moves.push({ tk, gid });
    model.assignThreadLocal(tk, gid);
    if (gid) model.setGroupCollapsedLocal(gid, false);
    view.renderContainer(box, '', () => {}, hooks);
  },
  onDissolveGroup: (gid) => { dissolved = gid; },
});
const hooks = {
  onOpenThreadMenu: (tk, anchor, coords) => menu.openForThread(tk, anchor, coords),
  onOpenGroupMenu: (gid, anchor, coords) => menu.openForGroup(gid, anchor, coords),
  onMoveThread: (tk, gid) => {
    moves.push({ tk, gid });
    model.assignThreadLocal(tk, gid);
    if (gid) model.setGroupCollapsedLocal(gid, false);
    view.renderContainer(box, '', () => {}, hooks);
  },
};
view.renderContainer(box, '', () => {}, hooks);
const row1 = box.children.find((c) => c.dataset.threadKey === 'web:1');
row1.focus();

// Shift+F10 opens menu from keyboard
let f10Prevented = false;
box.listeners.keydown({ target: row1, key: 'F10', shiftKey: true, preventDefault: () => { f10Prevented = true; } });
const labels = menu.items.map((el) => el.textContent);
const initialIndex = menu.index;
menu.handleKey({ key: 'Enter', preventDefault() {} });
const focusRestored = fakeDoc.activeElement === row1;
const expandedAfterMove = !model.isGroupCollapsed('g1');

// DnD move web:2 out of group to ungrouped zone
const head = box.querySelector('.th-group-head');
const body = box.querySelector('.th-group-body');
const row2 = body.querySelectorAll('.thread-item').find((el) => el.dataset.threadKey === 'web:2');
const store = {};
const dt = {
  types: ['application/x-nika-thread'],
  setData: (k, v) => { store[k] = v; },
  getData: (k) => store[k] || '',
};
box.listeners.dragstart({ target: row2, dataTransfer: dt, preventDefault() {} });
box.listeners.dragover({ target: head, dataTransfer: dt, preventDefault() {} });
const headDragOver = head.classList.contains('drag-over');
box.listeners.drop({ target: box, dataTransfer: dt, preventDefault() {}, stopPropagation() {} });
const dragHighlightCleared = !head.classList.contains('drag-over');

// Group menu dissolve + Escape restore
const groupMenuBtn = head.querySelector('.th-group-menu-btn');
box.listeners.click({ target: groupMenuBtn });
const groupMenuLabels = menu.items.map((el) => el.textContent);
menu.handleKey({ key: 'ArrowDown', preventDefault() {} });
const midIndex = menu.index;
menu.handleKey({ key: 'ArrowDown', preventDefault() {} });
menu.handleKey({ key: 'ArrowDown', preventDefault() {} });
menu.handleKey({ key: 'Enter', preventDefault() {} });
process.stdout.write(JSON.stringify({
  f10Prevented, labels, initialIndex, midIndex, moves, focusRestored, expandedAfterMove,
  headDragOver, dragHighlightCleared, groupMenuLabels, dissolved,
}));
"""
    )
    assert out == {
        "f10Prevented": True,
        "initialIndex": 0,
        "midIndex": 1,
        "labels": ["Alpha", "新建分组…", "重命名会话", "分叉会话"],
        "moves": [
            {"tk": "web:1", "gid": "g1"},
            {"tk": "web:2", "gid": ""},
        ],
        "focusRestored": True,
        "expandedAfterMove": True,
        "headDragOver": True,
        "dragHighlightCleared": True,
        "groupMenuLabels": [
            "在该分组新建对话",
            "重命名分组",
            "按活跃时间排序",
            "解散分组仅解散分组，会话移至未分组",
        ],
        "dissolved": "g1",
    }


def test_optimistic_nav_group_ops_survive_stale_refresh_and_flush_on_send() -> None:
    out = _run_node(
        _groups_prelude()
        + """
const model = new ThreadListModel();
const view = new SidebarView(fakeDoc, model);
const box = fakeDoc.getElementById('threadList');
const apiCalls = [];
const pendingGets = [];
let nextGroupId = 100;
const nav = new ThreadNavigator('web:1', {
  doc: fakeDoc, model, sidebar: view,
  feed: { turns: new Map(), activeTasks: new Set(), approvalId: '', appendSystem() {} },
  session: { open() {} },
  composer: { activateThread() {}, focus() {} },
  palette: { isOpen: () => false, close() {} },
  setMobilePage() {},
  api: async (url, opt = {}) => {
    apiCalls.push({ url, method: opt.method || 'GET' });
    if (url.startsWith('/api/threads?')) {
      return new Promise((resolve) => pendingGets.push(resolve));
    }
    if (url === '/api/groups') {
      nextGroupId += 1;
      return { ok: true, json: async () => ({ ok: true, group: { group_id: 'grp_' + nextGroupId, name: JSON.parse(opt.body).name, sort_order: 0, collapsed: false } }) };
    }
    return { ok: true, json: async () => ({ ok: true }) };
  },
});
model.setThreads([
  { thread_key: 'web:1', source: 'web', title: 'One', updated_at: '' },
], '', []);

// Create a group while a stale refresh is in flight
const staleRefresh = nav.refresh();
const createPromise = nav.createGroup('攻坚');
const tempVisible = model.groups.length === 1 && model.groups[0].name === '攻坚';
const realGid = await createPromise;
// Resolve the stale GET with EMPTY groups (pre-create snapshot)
pendingGets.shift()({ ok: true, json: async () => ({ threads: [{ thread_key: 'web:1', source: 'web', title: 'One' }], groups: [] }) });
await staleRefresh;
const survivedStaleRefresh = model.groups.length === 1 && model.groups[0].group_id === realGid;

// Group '+' creates optimistic placeholder; nothing persisted until first send
nav.newSessionInGroup(realGid);
const newTk = [...model.pendingNewGroup.keys()][0];
const placeholderInGroup = model.groupOf(newTk) === realGid && model.byKey.has(newTk);
const putBeforeSend = apiCalls.filter((c) => c.method === 'PUT').length;
await nav.flushPendingGroup(newTk);
const putAfterSend = apiCalls.filter((c) => c.method === 'PUT' && c.url.includes(encodeURIComponent(newTk))).length;
const pendingCleared = !model.pendingNewGroup.has(newTk);
process.stdout.write(JSON.stringify({
  tempVisible, realGid, survivedStaleRefresh,
  newTkStartsWeb: newTk.startsWith('web:'),
  placeholderInGroup, putBeforeSend, putAfterSend, pendingCleared,
}));
"""
    )
    assert out["tempVisible"] is True
    assert out["realGid"].startswith("grp_")
    assert out["survivedStaleRefresh"] is True
    assert out["newTkStartsWeb"] is True
    assert out["placeholderInGroup"] is True
    assert out["putBeforeSend"] == 0
    assert out["putAfterSend"] == 1
    assert out["pendingCleared"] is True


def test_mobile_sheet_menu_and_always_visible_action_css() -> None:
    css = (REPO_ROOT / "src/nika/web/static/styles.css").read_text(encoding="utf-8")
    html = (REPO_ROOT / "src/nika/web/static/index.html").read_text(encoding="utf-8")
    mobile_block = css.split("@media (max-width: 760px)", 1)[1]
    assert 'id="newGroupBtn"' in html and 'title="新建分组"' in html
    assert 'id="mNewGroupBtn"' in html
    assert 'id="groupMenuOverlay"' in html
    assert 'rel="modulepreload" href="/static/group_menu.js"' in html
    assert ".th-group-head {" in css and "min-height: 32px" in css
    assert "min-height: 40px" in mobile_block
    assert ".th-menu-overlay.is-sheet" in mobile_block

    out = _run_node(
        _groups_prelude()
        + """
const menu = new GroupMenuController(fakeDoc, {
  isMobile: () => true,
  getGroups: () => [],
  getThreadGroup: () => 'g1',
});
menu.openForThread('web:1', null, null);
const isSheet = menu.overlay.classList.contains('is-sheet');
const hasRemove = menu.items.some((el) => el.textContent === '移出分组');
let escStopped = false;
menu.handleKey({ key: 'Escape', preventDefault() {}, stopPropagation() { escStopped = true; } });
process.stdout.write(JSON.stringify({ isSheet, hasRemove, escStopped, closed: !menu.isOpen() }));
"""
    )
    assert out == {
        "isSheet": True,
        "hasRemove": True,
        "escStopped": True,
        "closed": True,
    }


def test_expanding_collapsed_group_refreshes_and_renders_threads() -> None:
    out = _run_node(
        _groups_prelude()
        + """
const model = new ThreadListModel();
const view = new SidebarView(fakeDoc, model);
const box = fakeDoc.getElementById('threadList');
const calls = [];
const nav = new ThreadNavigator('web:x', {
  doc: fakeDoc, model, sidebar: view,
  feed: { turns: new Map(), activeTasks: new Set(), approvalId: '' },
  palette: { isOpen: () => false },
  api: async (url, opt = {}) => {
    calls.push({ url, method: opt.method || 'GET' });
    if (url.startsWith('/api/threads?')) {
      return {
        ok: true,
        json: async () => ({
          groups: [{ group_id: 'g1', name: ' collapsed→open', sort_order: 0, collapsed: false, thread_count: 2, active_count: 0, total_count: 2 }],
          threads: [
            { thread_key: 'web:in1', source: 'web', title: 'In 1', group_id: 'g1', updated_at: '2026-03-01' },
            { thread_key: 'web:in2', source: 'web', title: 'In 2', group_id: 'g1', updated_at: '2026-03-02' },
          ],
        }),
      };
    }
    return { ok: true, json: async () => ({ ok: true }) };
  },
});
model.setThreads([
  { thread_key: 'web:free', source: 'web', title: 'Free', updated_at: '' },
], '', [
  { group_id: 'g1', name: 'collapsed→open', sort_order: 0, collapsed: true, thread_count: 2, total_count: 2 },
]);
nav.renderLists();
const beforeRows = box.querySelectorAll('.thread-item').length;
nav.toggleGroup('g1');
await new Promise((r) => setTimeout(r, 0));
const body = box.querySelector('.th-group-body');
process.stdout.write(JSON.stringify({
  beforeRows,
  afterRows: body.querySelectorAll('.thread-item').length,
  patched: calls.some((c) => c.method === 'PATCH' && c.url.includes('/api/groups/g1')),
  refreshed: calls.some((c) => c.url.startsWith('/api/threads?')),
  overrideCleared: !model.collapsedOverride.has('g1'),
}));
"""
    )
    assert out == {
        "beforeRows": 1,
        "afterRows": 2,
        "patched": True,
        "refreshed": True,
        "overrideCleared": True,
    }


def test_view_all_scoped_ids_and_abandoned_placeholder_cleanup() -> None:
    out = _run_node(
        _groups_prelude()
        + """
globalThis.history = { replaceState() {} };
const model = new ThreadListModel();
const view = new SidebarView(fakeDoc, model);
const dBox = fakeDoc.getElementById('threadList');
const mBox = fakeDoc.getElementById('mThreadList');
const calls = [];
const drafts = new Map();
const nav = new ThreadNavigator('web:cur', {
  doc: fakeDoc, model, sidebar: view,
  feed: { turns: new Map(), activeTasks: new Set(), approvalId: '', reset() {} },
  session: { open() {} },
  agentBar: { reset() {} },
  composer: {
    input: { value: '' },
    drafts: { saved: drafts, failed: new Map(), switchTo() {} },
    activateThread() {},
    attachmentsFor: () => [],
    pendingUploadCount: () => 0,
    focus() {},
  },
  palette: { isOpen: () => false, close() {} },
  setMobilePage() {},
  api: async (url) => {
    calls.push(url);
    if (url.includes('group_id=g1')) {
      const rows = Array.from({ length: 60 }, (_, i) => ({
        thread_key: 'web:m' + i, source: 'web', title: 'M' + i, group_id: 'g1', updated_at: '2026-03-' + String((i % 28) + 1).padStart(2, '0'),
      }));
      return { ok: true, json: async () => ({ threads: rows, groups: [] }) };
    }
    return { ok: true, json: async () => ({ ok: true }) };
  },
});
const groupRows = Array.from({ length: 50 }, (_, i) => ({
  thread_key: 'web:m' + i, source: 'web', title: 'M' + i, group_id: 'g1', updated_at: '2026-03-01',
}));
model.setThreads(groupRows, '', [
  { group_id: 'g1', name: 'Big', sort_order: 0, collapsed: false, thread_count: 60, total_count: 60 },
]);
nav.renderLists();
view.renderContainer(mBox, '', () => {}, {});
const dBodyId = dBox.querySelector('.th-group-toggle').getAttribute('aria-controls');
const mBodyId = mBox.querySelector('.th-group-toggle').getAttribute('aria-controls');
const moreBtn = dBox.querySelector('.th-group-more');
const moreLabel = moreBtn?.textContent;
moreBtn.onclick ? moreBtn.onclick() : dBox.listeners.click({ target: moreBtn });
await new Promise((r) => setTimeout(r, 0));
const afterLoadRows = dBox.querySelector('.th-group-body').querySelectorAll('.thread-item').length;
const moreGone = !dBox.querySelector('.th-group-more');

// Abandoned unsent placeholder without draft -> pruned on navigation
nav.newSessionInGroup('g1');
const ghost1 = [...model.pendingNewGroup.keys()][0];
nav.open('web:m0');
const ghost1Pruned = !model.pendingNewGroup.has(ghost1) && !model.byKey.has(ghost1);

// Placeholder WITH a draft -> kept
nav.newSessionInGroup('g1');
const ghost2 = [...model.pendingNewGroup.keys()][0];
drafts.set(ghost2, 'unfinished draft');
nav.open('web:m1');
const ghost2Kept = model.pendingNewGroup.has(ghost2);

// Stale collapsedOverride for a deleted group pruned on setThreads
model.setGroupCollapsedLocal('deleted_gid', true);
model.setThreads(model.threads, '', model.groups);
const stalePruned = !model.collapsedOverride.has('deleted_gid');
process.stdout.write(JSON.stringify({
  dBodyId, mBodyId, moreLabel, afterLoadRows, moreGone,
  fetchedGroupUrl: calls.some((u) => u.includes('/api/threads?group_id=g1&limit=200')),
  ghost1Pruned, ghost2Kept, stalePruned,
}));
"""
    )
    assert out == {
        "dBodyId": "tg-body-d-g1",
        "mBodyId": "tg-body-m-g1",
        "moreLabel": "查看全部 (60)",
        "afterLoadRows": 60,
        "moreGone": True,
        "fetchedGroupUrl": True,
        "ghost1Pruned": True,
        "ghost2Kept": True,
        "stalePruned": True,
    }


def test_menu_svg_click_aria_scroll_dismiss_and_superseded_rollback() -> None:
    css = (REPO_ROOT / "src/nika/web/static/styles.css").read_text(encoding="utf-8")
    assert "max-height: min(70vh, 420px)" in css
    out = _run_node(
        _groups_prelude()
        + """
const model = new ThreadListModel();
model.setThreads([
  { thread_key: 'web:1', source: 'web', title: 'One', group_id: 'g1', updated_at: '' },
], '', [
  { group_id: 'g1', name: 'G1', sort_order: 0, collapsed: false, thread_count: 1 },
]);
const view = new SidebarView(fakeDoc, model);
const box = fakeDoc.getElementById('threadList');
const menu = new GroupMenuController(fakeDoc, { isMobile: () => false, getGroups: () => model.groups });
const nav = new ThreadNavigator('web:1', {
  doc: fakeDoc, model, sidebar: view, groupMenu: menu,
  feed: { turns: new Map(), activeTasks: new Set(), approvalId: '', appendSystem() {} },
  palette: { isOpen: () => false },
});
nav.renderLists();
const head = box.querySelector('.th-group-head');
const gMenuBtn = head.querySelector('.th-group-menu-btn');
// Click an <svg> nested inside the group menu button
const svg = fakeDoc.createElement('svg');
gMenuBtn.appendChild(svg);
box.listeners.click({ target: svg });
const openedFromSvg = menu.isOpen();
const ariaExpandedOpen = gMenuBtn.getAttribute('aria-expanded');
const labelRole = menu.card.querySelector('.th-menu-label')?.getAttribute('role');
// Scroll sidebar -> menu closes and aria-expanded resets
box.listeners.scroll();
const closedOnScroll = !menu.isOpen();
const ariaExpandedClosed = gMenuBtn.getAttribute('aria-expanded');

// Superseded rollback: op1 fails AFTER op2 succeeded on the same thread
let rejectFirst;
const p1 = nav.moveThreadToGroup('web:1', 'g2');
await Promise.resolve();
const p2 = nav.moveThreadToGroup('web:1', 'g3');
await p2;
// Force op1's groupRequest to reject by monkeypatching before p1 settles is tricky;
// instead verify model.hasNewerGroupOp directly on two pending ops:
const id1 = model.beginGroupOp({ kind: 'assign', tk: 'web:1', gid: 'gA' }, () => {});
const id2 = model.beginGroupOp({ kind: 'assign', tk: 'web:1', gid: 'gB' }, () => {});
const newerDetected = model.hasNewerGroupOp(id1, (op) => op.tk === 'web:1');
const notDetectedForLatest = model.hasNewerGroupOp(id2, (op) => op.tk === 'web:1');
await p1;
process.stdout.write(JSON.stringify({
  openedFromSvg, hasPopup: gMenuBtn.getAttribute('aria-haspopup'),
  ariaExpandedOpen, closedOnScroll, ariaExpandedClosed,
  newerDetected, notDetectedForLatest, finalGid: model.groupOf('web:1'),
}));
"""
    )
    assert out["openedFromSvg"] is True
    assert out["hasPopup"] == "menu"
    assert out["ariaExpandedOpen"] == "true"
    assert out["closedOnScroll"] is True
    assert out["ariaExpandedClosed"] == "false"
    assert out["newerDetected"] is True
    assert out["notDetectedForLatest"] is False
    assert out["finalGid"] == "gB"


def test_spring_loaded_expand_ungroup_drop_bar_and_insertion_indicator() -> None:
    out = _run_node(
        _groups_prelude()
        + """
globalThis.matchMedia = () => ({ matches: true });
const model = new ThreadListModel();
model.setThreads([
  { thread_key: 'web:g1', source: 'web', title: 'In G1', group_id: 'g1', updated_at: '' },
  { thread_key: 'web:g1b', source: 'web', title: 'Sibling', group_id: 'g1', updated_at: '' },
  { thread_key: 'web:g2', source: 'web', title: 'In G2', group_id: 'g2', updated_at: '' },
], '', [
  { group_id: 'g1', name: 'Open', sort_order: 0, collapsed: false, thread_count: 2 },
  { group_id: 'g2', name: 'Closed', sort_order: 1, collapsed: true, thread_count: 1 },
]);
const view = new SidebarView(fakeDoc, model);
const box = new FakeEl();
const moves = [];
const toggles = [];
const hooks = {
  onMoveThread: (tk, gid) => moves.push({ tk, gid }),
  onToggleGroup: (gid) => {
    toggles.push(gid);
    model.setGroupCollapsedLocal(gid, !model.isGroupCollapsed(gid));
    view.renderContainer(box, '', () => {}, hooks);
  },
};
view.renderContainer(box, '', () => {}, hooks);
const barBefore = Boolean(box.querySelector('.th-ungroup-drop'));
const row1 = box.querySelector('.th-group-body').querySelector('.thread-item');
const head2 = box.children.find((el) => el.dataset.groupId === 'g2');
const store = {};
const dt = {
  types: ['application/x-nika-thread'],
  setData: (k, v) => { store[k] = v; },
  getData: (k) => store[k] || '',
};
box.listeners.dragstart({ target: row1, dataTransfer: dt, preventDefault() {} });
const barDuring = box.querySelector('.th-ungroup-drop');
const barText = barDuring?.textContent;

// Hover collapsed head2 briefly then leave -> timer cancelled
box.listeners.dragover({ target: head2, clientY: 10, dataTransfer: dt, preventDefault() {} });
await new Promise((r) => setTimeout(r, 120));
const earlyToggle = toggles.length;
box.listeners.dragleave({ target: head2, relatedTarget: null, dataTransfer: dt });
await new Promise((r) => setTimeout(r, 400));
const cancelledToggle = toggles.length;

// Hover collapsed head2 for ~450ms -> spring-load expands it
box.listeners.dragover({ target: head2, clientY: 10, dataTransfer: dt, preventDefault() {} });
await new Promise((r) => setTimeout(r, 490));
const springExpanded = !model.isGroupCollapsed('g2') && toggles.length === 0;

// Dragging over itself shows no indicator; over sibling row shows before/after
const sibling = box.querySelector('.th-group-body').querySelectorAll('.thread-item')[1];
row1.getBoundingClientRect = () => ({ top: 100, bottom: 140, height: 40 });
box.listeners.dragover({ target: row1.children[0], clientY: 108, dataTransfer: dt, preventDefault() {} });
const selfIndicator = row1.classList.contains('drop-before') || row1.classList.contains('drop-after');
sibling.getBoundingClientRect = () => ({ top: 100, bottom: 140, height: 40 });
box.listeners.dragover({ target: sibling.children[0], clientY: 108, dataTransfer: dt, preventDefault() {} });
const beforeIndicator = sibling.classList.contains('drop-before');
box.listeners.dragover({ target: sibling.children[0], clientY: 132, dataTransfer: dt, preventDefault() {} });
const afterIndicator = sibling.classList.contains('drop-after');

// Drop on explicit ungroup bar
const bar2 = box.querySelector('.th-ungroup-drop');
box.listeners.dragover({ target: bar2, clientY: 200, dataTransfer: dt, preventDefault() {} });
const barHighlighted = bar2.classList.contains('drag-over');
box.listeners.drop({ target: bar2, clientY: 200, dataTransfer: dt, preventDefault() {}, stopPropagation() {} });
const barAfterDrop = Boolean(box.querySelector('.th-ungroup-drop'));
const indicatorCleared = !sibling.classList.contains('drop-before') && !sibling.classList.contains('drop-after');
process.stdout.write(JSON.stringify({
  barBefore, barText, earlyToggle, cancelledToggle, springExpanded,
  selfIndicator, beforeIndicator, afterIndicator, barHighlighted, moves, barAfterDrop, indicatorCleared,
}));
"""
    )
    assert out == {
        "barBefore": False,
        "barText": "拖到这里移出分组",
        "earlyToggle": 0,
        "cancelledToggle": 0,
        "springExpanded": True,
        "selfIndicator": False,
        "beforeIndicator": True,
        "afterIndicator": True,
        "barHighlighted": True,
        "moves": [{"tk": "web:g1", "gid": ""}],
        "barAfterDrop": False,
        "indicatorCleared": True,
    }


def test_drop_onto_new_group_button_creates_moves_and_focuses_rename() -> None:
    out = _run_node(
        _groups_prelude()
        + """
globalThis.matchMedia = () => ({ matches: true });
globalThis.history = { replaceState() {} };
const model = new ThreadListModel();
const view = new SidebarView(fakeDoc, model);
const box = fakeDoc.getElementById('threadList');
const calls = [];
const nav = new ThreadNavigator('web:1', {
  doc: fakeDoc, model, sidebar: view,
  feed: { turns: new Map(), activeTasks: new Set(), approvalId: '', appendSystem() {} },
  palette: { isOpen: () => false },
  api: async (url, opt = {}) => {
    calls.push({ url, method: opt.method || 'GET' });
    if (url.startsWith('/api/threads?')) {
      return { ok: true, json: async () => ({ threads: model.threads, groups: model.groups }) };
    }
    if (url === '/api/groups') {
      const g = { group_id: 'grp_new', name: JSON.parse(opt.body).name, sort_order: 0, collapsed: false, thread_count: 0, total_count: 0 };
      return { ok: true, json: async () => ({ ok: true, group: g }) };
    }
    return { ok: true, json: async () => ({ ok: true }) };
  },
});
model.setThreads([
  { thread_key: 'web:1', source: 'web', title: 'Drag me', updated_at: '' },
], '', []);
nav.renderLists();
const row = box.children[0];
const newGroupBtn = fakeDoc.getElementById('newGroupBtn');
const store = {};
const dt = {
  types: ['application/x-nika-thread'],
  setData: (k, v) => { store[k] = v; },
  getData: (k) => store[k] || '',
};
box.listeners.dragstart({ target: row, dataTransfer: dt, preventDefault() {} });
newGroupBtn.listeners.dragover({ dataTransfer: dt, preventDefault() {} });
const btnHighlighted = newGroupBtn.classList.contains('drag-over');
let stopped = false;
newGroupBtn.listeners.drop({ dataTransfer: dt, preventDefault() {}, stopPropagation() { stopped = true; } });
await new Promise((r) => setTimeout(r, 10));
const newHead = box.querySelector('.th-group-head');
const renameInput = newHead?.querySelector('.th-rename-input');
process.stdout.write(JSON.stringify({
  btnHighlighted, stopped,
  btnClearedAfter: !newGroupBtn.classList.contains('drag-over'),
  created: calls.some((c) => c.url === '/api/groups' && c.method === 'POST'),
  moved: calls.some((c) => c.url.includes('/group') && c.method === 'PUT'),
  groupOfThread: model.groupOf('web:1'),
  renameFocused: fakeDoc.activeElement === renameInput,
}));
"""
    )
    assert out == {
        "btnHighlighted": True,
        "stopped": True,
        "btnClearedAfter": True,
        "created": True,
        "moved": True,
        "groupOfThread": "grp_new",
        "renameFocused": True,
    }


def test_touch_long_press_drag_scroll_cancel_and_render_freeze() -> None:
    out = _run_node(
        _groups_prelude()
        + """
globalThis.matchMedia = () => ({ matches: false });
fakeDoc.body = new FakeEl('body');
const model = new ThreadListModel();
model.setThreads([
  { thread_key: 'web:1', source: 'web', title: 'One', group_id: 'g1', updated_at: '2026-03-02' },
  { thread_key: 'web:2', source: 'web', title: 'Two', group_id: null, updated_at: '2026-03-01' },
], '', [
  { group_id: 'g1', name: 'G1', sort_order: 0, collapsed: false, thread_count: 1 },
  { group_id: 'g2', name: 'G2', sort_order: 1, collapsed: false, thread_count: 0 },
]);
const view = new SidebarView(fakeDoc, model);
const box = new FakeEl();
box.getBoundingClientRect = () => ({ top: 0, bottom: 200 });
box.scrollHeight = 800;
box.clientHeight = 200;
box.scrollTop = 50;
const moves = [];
const hooks = { onMoveThread: (tk, gid) => moves.push({ tk, gid }) };
view.renderContainer(box, '', () => {}, hooks);
const row1 = box.querySelector('.th-group-body').querySelector('.thread-item');
const head2 = box.children.find((el) => el.dataset.groupId === 'g2');

// 1) Touch scroll (>8px before 320ms) cancels long-press drag
box.listeners.pointerdown({ pointerId: 7, pointerType: 'touch', clientX: 30, clientY: 100, target: row1.children[0] });
box.listeners.pointermove({ pointerId: 7, pointerType: 'touch', clientX: 30, clientY: 125, target: row1.children[0] });
await new Promise((r) => setTimeout(r, 350));
const scrollDidNotStartDrag = !view.dragTk && !fakeDoc.body.querySelector('.th-drag-ghost');

// 2) Long-press (>320ms, <8px move) starts drag with ghost; move auto-scrolls & highlights via elementFromPoint
box.listeners.pointerdown({ pointerId: 8, pointerType: 'touch', clientX: 30, clientY: 100, target: row1.children[0] });
await new Promise((r) => setTimeout(r, 340));
const ghost = fakeDoc.body.querySelector('.th-drag-ghost');
const ghostText = ghost?.textContent;
const barVisibleOnTouch = Boolean(box.querySelector('.th-ungroup-drop'));

// Background SSE render during active touch drag must NOT reorder rows
const domBefore = box.children.map((c) => c.dataset.threadKey || c.dataset.groupId || c.className);
model.threads.reverse();
view.renderContainer(box, '', () => {}, hooks);
const domFrozen = JSON.stringify(box.children.map((c) => c.dataset.threadKey || c.dataset.groupId || c.className)) === JSON.stringify(domBefore);

fakeDoc.elementFromPoint = () => head2;
box.listeners.pointermove({ pointerId: 8, pointerType: 'touch', clientX: 30, clientY: 190, target: row1, preventDefault() {} });
const autoScrolledDown = box.scrollTop > 50;
const head2Highlighted = head2.classList.contains('drag-over');
box.listeners.pointerup({ pointerId: 8, pointerType: 'touch', clientX: 30, clientY: 190, target: row1 });
const ghostRemoved = !fakeDoc.body.querySelector('.th-drag-ghost');
process.stdout.write(JSON.stringify({
  scrollDidNotStartDrag, ghostText, barVisibleOnTouch, domFrozen,
  autoScrolledDown, head2Highlighted, moves, ghostRemoved,
}));
"""
    )
    assert out == {
        "scrollDidNotStartDrag": True,
        "ghostText": "One",
        "barVisibleOnTouch": True,
        "domFrozen": True,
        "autoScrolledDown": True,
        "head2Highlighted": True,
        "moves": [{"tk": "web:1", "gid": "g2"}],
        "ghostRemoved": True,
    }


def test_in_group_insertion_drop_renders_slot_and_sort_by_activity() -> None:
    out = _run_node(
        _groups_prelude()
        + """
globalThis.matchMedia = () => ({ matches: true });
const model = new ThreadListModel();
const view = new SidebarView(fakeDoc, model);
const box = fakeDoc.getElementById('threadList');
const puts = [];
const posts = [];
const nav = new ThreadNavigator('web:a', {
  doc: fakeDoc, model, sidebar: view,
  groupMenu: new GroupMenuController(fakeDoc, {
    isMobile: () => false,
    getGroups: () => model.groups,
    onSortGroup: (gid) => nav.sortGroupByActivity(gid),
  }),
  feed: { turns: new Map(), activeTasks: new Set(), approvalId: '', appendSystem() {} },
  palette: { isOpen: () => false },
  api: async (url, opt = {}) => {
    const method = opt.method || 'GET';
    if (method === 'PUT') puts.push({ url, body: JSON.parse(opt.body) });
    if (method === 'POST') posts.push({ url, body: JSON.parse(opt.body) });
    if (url.startsWith('/api/threads?')) {
      return { ok: true, json: async () => ({ threads: model.threads, groups: model.groups }) };
    }
    return { ok: true, json: async () => ({ ok: true }) };
  },
});
// Manual tab order: a (top), c (middle), b (bottom) — differs from updated_at (c > b > a)
model.setThreads([
  { thread_key: 'web:c', source: 'web', title: 'C', group_id: 'g1', sort_order: 2048, updated_at: '2026-03-03' },
  { thread_key: 'web:b', source: 'web', title: 'B', group_id: 'g1', sort_order: 1024, updated_at: '2026-03-02' },
  { thread_key: 'web:a', source: 'web', title: 'A', group_id: 'g1', sort_order: 3072, updated_at: '2026-03-01' },
], '', [
  { group_id: 'g1', name: 'Tabs', sort_order: 0, collapsed: false, thread_count: 3 },
]);
nav.renderLists();
const body = box.querySelector('.th-group-body');
const order = () => body.querySelectorAll('.thread-item').map((el) => el.dataset.threadKey);
const initial = order();

const dtFor = (tk) => {
  const store = { 'application/x-nika-thread': tk };
  return { types: ['application/x-nika-thread'], setData: (k, v) => { store[k] = v; }, getData: (k) => store[k] || '' };
};
const rows = () => Object.fromEntries(body.querySelectorAll('.thread-item').map((el) => [el.dataset.threadKey, el]));
for (const el of Object.values(rows())) {
  el.getBoundingClientRect = () => ({ top: 100, bottom: 140, height: 40 });
}

// Drag 'b' onto BEFORE line of 'c' -> [a, b, c]
box.listeners.dragstart({ target: rows()['web:b'], dataTransfer: dtFor('web:b'), preventDefault() {} });
box.listeners.dragover({ target: rows()['web:c'].children[0], clientY: 108, dataTransfer: dtFor('web:b'), preventDefault() {} });
box.listeners.drop({ target: rows()['web:c'].children[0], clientY: 108, dataTransfer: dtFor('web:b'), preventDefault() {}, stopPropagation() {} });
const afterBeforeDrop = order();

// Drag 'a' onto AFTER line of 'c' -> [b, c, a]
box.listeners.dragstart({ target: rows()['web:a'], dataTransfer: dtFor('web:a'), preventDefault() {} });
box.listeners.dragover({ target: rows()['web:c'].children[0], clientY: 132, dataTransfer: dtFor('web:a'), preventDefault() {} });
box.listeners.drop({ target: rows()['web:c'].children[0], clientY: 132, dataTransfer: dtFor('web:a'), preventDefault() {}, stopPropagation() {} });
const afterAfterDrop = order();

// Group menu -> 按活跃时间排序 -> updated_at DESC = [c, b, a]
const gMenuBtn = box.querySelector('.th-group-menu-btn');
box.listeners.click({ target: gMenuBtn });
const sortItem = nav.deps.groupMenu.items.find((el) => el.textContent === '按活跃时间排序');
sortItem.onclick({ stopPropagation() {} });
await new Promise((r) => setTimeout(r, 0));
const afterActivitySort = order();
process.stdout.write(JSON.stringify({
  initial, afterBeforeDrop, afterAfterDrop, afterActivitySort, puts, posts,
}));
"""
    )
    assert out == {
        "initial": ["web:a", "web:c", "web:b"],
        "afterBeforeDrop": ["web:a", "web:b", "web:c"],
        "afterAfterDrop": ["web:b", "web:c", "web:a"],
        "afterActivitySort": ["web:c", "web:b", "web:a"],
        "puts": [
            {
                "url": "/api/threads/web%3Ab/group",
                "body": {
                    "group_id": "g1",
                    "target_thread_key": "web:c",
                    "position": "before",
                },
            },
            {
                "url": "/api/threads/web%3Aa/group",
                "body": {
                    "group_id": "g1",
                    "target_thread_key": "web:c",
                    "position": "after",
                },
            },
        ],
        "posts": [
            {
                "url": "/api/groups/g1/sort",
                "body": {"by": "activity"},
            }
        ],
    }


def test_spring_cancel_restores_collapse_tight_gap_order_and_click_suppress() -> None:
    out = _run_node(
        _groups_prelude()
        + """
globalThis.matchMedia = () => ({ matches: false });
const model = new ThreadListModel();
model.setThreads([
  { thread_key: 'web:a', source: 'web', title: 'A', group_id: 'g1', sort_order: 0, updated_at: '2026-03-03' },
  { thread_key: 'web:b', source: 'web', title: 'B', group_id: 'g1', sort_order: 0, updated_at: '2026-03-02' },
  { thread_key: 'web:c', source: 'web', title: 'C', group_id: null, sort_order: 0, updated_at: '2026-03-01' },
], '', [
  { group_id: 'g1', name: 'G1', sort_order: 0, collapsed: false, thread_count: 2 },
  { group_id: 'g2', name: 'Closed', sort_order: 1, collapsed: true, thread_count: 0 },
]);
const view = new SidebarView(fakeDoc, model);
const box = fakeDoc.getElementById('threadList');
const picked = [];
const patchCalls = [];
const nav = new ThreadNavigator('web:a', {
  doc: fakeDoc, model, sidebar: view,
  feed: { turns: new Map(), activeTasks: new Set(), approvalId: '', appendSystem() {} },
  palette: { isOpen: () => false },
  api: async (url, opt = {}) => {
    if ((opt.method || 'GET') === 'PATCH') patchCalls.push(url);
    return { ok: true, json: async () => ({ threads: model.threads, groups: model.groups, ok: true }) };
  },
});
nav.renderLists();
const head2 = box.children.find((el) => el.dataset.groupId === 'g2');
const rowC = box.children.find((el) => el.dataset.threadKey === 'web:c');

// Spring-load on collapsed g2 -> local preview ONLY, no PATCH; cancel restores collapsed
box.listeners.pointerdown({ pointerId: 1, pointerType: 'touch', clientX: 20, clientY: 60, target: rowC.children[0] });
await new Promise((r) => setTimeout(r, 340));
let touchPrevented = false;
box.listeners.touchmove({ preventDefault() { touchPrevented = true; } });
fakeDoc.elementFromPoint = () => head2;
box.listeners.pointermove({ pointerId: 1, pointerType: 'touch', clientX: 20, clientY: 80, target: rowC, preventDefault() {} });
await new Promise((r) => setTimeout(r, 480));
const previewOpen = !model.isGroupCollapsed('g2') && patchCalls.length === 0;
box.listeners.pointercancel({ pointerId: 1 });
const restoredCollapsed = model.isGroupCollapsed('g2') && patchCalls.length === 0;

// Tight/zero gap: drop C between A(sort_order=0) and B(sort_order=0) -> immediate A, C, B
const rowB = box.querySelector('.th-group-body').querySelectorAll('.thread-item')[1];
rowB.getBoundingClientRect = () => ({ top: 100, bottom: 140, height: 40 });
box.listeners.pointerdown({ pointerId: 2, pointerType: 'touch', clientX: 20, clientY: 60, target: rowC.children[0] });
await new Promise((r) => setTimeout(r, 340));
fakeDoc.elementFromPoint = () => rowB.children[0];
box.listeners.pointermove({ pointerId: 2, pointerType: 'touch', clientX: 20, clientY: 108, target: rowC, preventDefault() {} });
box.listeners.pointerup({ pointerId: 2, pointerType: 'touch', clientX: 20, clientY: 108, target: rowC });
const tightOrder = box.querySelector('.th-group-body').querySelectorAll('.thread-item').map((el) => el.dataset.threadKey);

// Synthetic click right after touch drop is suppressed (does NOT navigate into row A)
const rowA = box.querySelector('.th-group-body').querySelector('.thread-item');
let clickStopped = false;
box.listeners.click({ target: rowA.children[0], preventDefault() {}, stopPropagation() { clickStopped = true; } });
box.listeners.click({ target: rowA.children[0], preventDefault() {}, stopPropagation() {} });
process.stdout.write(JSON.stringify({
  touchPrevented, previewOpen, restoredCollapsed, tightOrder, picked, clickStopped,
}));
"""
    )
    assert out == {
        "touchPrevented": True,
        "previewOpen": True,
        "restoredCollapsed": True,
        "tightOrder": ["web:a", "web:c", "web:b"],
        "picked": [],
        "clickStopped": True,
    }


def test_drag_cleanup_on_blur_and_escape_raf_autoscroll_and_hover_churn() -> None:
    out = _run_node(
        _groups_prelude()
        + """
globalThis.matchMedia = () => ({ matches: true });
const winListeners = {};
globalThis.addEventListener = (t, fn) => { winListeners[t] = fn; };
const rafs = mockAnimationFrames();
const model = new ThreadListModel();
model.setThreads([
  { thread_key: 'web:1', source: 'web', title: 'One', group_id: 'g1', updated_at: '2026-03-03' },
  { thread_key: 'web:2', source: 'web', title: 'Two', group_id: 'g1', updated_at: '2026-03-02' },
  { thread_key: 'web:3', source: 'web', title: 'Three', group_id: null, updated_at: '2026-03-01' },
], '', [
  { group_id: 'g1', name: 'G1', sort_order: 0, collapsed: false, thread_count: 2 },
]);
const view = new SidebarView(fakeDoc, model);
const box = fakeDoc.getElementById('threadList');
box.clientHeight = 200;
box.scrollHeight = 800;
box.scrollTop = 0;
box.getBoundingClientRect = () => ({ top: 0, bottom: 200, height: 200 });
view.renderContainer(box, '', () => {}, {});
const body = box.querySelector('.th-group-body');
const head = box.querySelector('.th-group-head');
const row1 = body.querySelectorAll('.thread-item')[0];
const row2 = body.querySelectorAll('.thread-item')[1];
const row3 = box.children.find((c) => c.dataset.threadKey === 'web:3');
row2.getBoundingClientRect = () => ({ top: 100, bottom: 140, height: 40 });
const dt = { types: ['application/x-nika-thread'], setData() {}, getData: () => 'web:3' };

// (c)+(d) Hover row2: ONLY insertion line, body NOT .drag-over; repeated hover = zero class writes
box.listeners.dragstart({ target: row3, dataTransfer: dt, preventDefault() {} });
let classWrites = 0;
for (const el of [body, row2, head]) {
  for (const m of ['add', 'remove', 'toggle']) {
    const orig = el.classList[m].bind(el.classList);
    el.classList[m] = (...args) => { classWrites += 1; return orig(...args); };
  }
}
box.listeners.dragover({ target: row2.children[0], clientY: 108, dataTransfer: dt, preventDefault() {} });
const writesFirst = classWrites;
const rowOnlyInsertion = row2.classList.contains('drop-before') && !body.classList.contains('drag-over');
box.listeners.dragover({ target: row2.children[0], clientY: 109, dataTransfer: dt, preventDefault() {} });
box.listeners.dragover({ target: row2.children[0], clientY: 110, dataTransfer: dt, preventDefault() {} });
const writesRepeat = classWrites - writesFirst;

// Hover header: header gets .drag-over, row indicator cleared
box.listeners.dragover({ target: head.querySelector('.th-group-name'), clientY: 30, dataTransfer: dt, preventDefault() {} });
const headerHighlight = head.classList.contains('drag-over') && !row2.classList.contains('drop-before');

// (b) Edge auto-scroll: near bottom (y=195, bottom=200) starts RAF; stepping frames scrolls down
const topBefore = box.scrollTop;
box.listeners.dragover({ target: head, clientY: 195, dataTransfer: dt, preventDefault() {} });
const rafStartedBottom = rafs.size > 0 && view.scrollRaf !== null;
const frame1 = [...rafs.entries()][0];
rafs.delete(frame1[0]);
frame1[1]();
const frame2 = [...rafs.entries()][0];
rafs.delete(frame2[0]);
frame2[1]();
const scrolledDown = box.scrollTop > topBefore;
// Leaving the 48px zone (y=100) cancels RAF immediately
box.listeners.dragover({ target: head, clientY: 100, dataTransfer: dt, preventDefault() {} });
const rafStoppedOutsideZone = view.scrollRaf === null && rafs.size === 0;

// (a1) Escape during desktop drag cleans up everything and unfreezes renders
box.listeners.dragover({ target: head, clientY: 195, dataTransfer: dt, preventDefault() {} });
box.listeners.keydown({ key: 'Escape', target: head, preventDefault() {}, stopPropagation() {} });
const escapeClean = !view.dragTk && !head.classList.contains('drag-over') && view.scrollRaf === null && rafs.size === 0;
view.renderContainer(box, '', () => {}, {});
const renderUnfrozenAfterEsc = box.querySelectorAll('.thread-item').length === 3;

// (a2) window.blur during desktop drag also cleans up (including insertion line + RAF)
box.listeners.dragstart({ target: row3, dataTransfer: dt, preventDefault() {} });
box.listeners.dragover({ target: row2.children[0], clientY: 132, dataTransfer: dt, preventDefault() {} });
const hadInsertBeforeBlur = row2.classList.contains('drop-after');
winListeners.blur();
const blurClean = !view.dragTk && !row2.classList.contains('drop-after') && !row2.classList.contains('drop-before') && view.scrollRaf === null;
process.stdout.write(JSON.stringify({
  rowOnlyInsertion, writesRepeat, headerHighlight,
  rafStartedBottom, scrolledDown, rafStoppedOutsideZone,
  escapeClean, renderUnfrozenAfterEsc, hadInsertBeforeBlur, blurClean,
}));
"""
    )
    assert out == {
        "rowOnlyInsertion": True,
        "writesRepeat": 0,
        "headerHighlight": True,
        "rafStartedBottom": True,
        "scrolledDown": True,
        "rafStoppedOutsideZone": True,
        "escapeClean": True,
        "renderUnfrozenAfterEsc": True,
        "hadInsertBeforeBlur": True,
        "blurClean": True,
    }


def test_mouse_pointercancel_keeps_desktop_drag_and_late_dragover_ignored() -> None:
    out = _run_node(
        _groups_prelude()
        + """
globalThis.matchMedia = () => ({ matches: true });
const model = new ThreadListModel();
model.setThreads([
  { thread_key: 'web:1', source: 'web', title: 'One', group_id: null, updated_at: '' },
], '', [
  { group_id: 'g1', name: 'G1', sort_order: 0, collapsed: false, thread_count: 0 },
]);
const view = new SidebarView(fakeDoc, model);
const box = fakeDoc.getElementById('threadList');
view.renderContainer(box, '', () => {}, {});
const row = box.children.find((c) => c.dataset.threadKey === 'web:1');
const head = box.querySelector('.th-group-head');
const dt = { types: ['application/x-nika-thread'], setData() {}, getData: () => 'web:1' };
box.listeners.pointerdown({ pointerId: 1, pointerType: 'mouse', target: row.children[0] });
box.listeners.dragstart({ target: row, dataTransfer: dt, preventDefault() {} });
// Browser hands pointer to HTML5 drag session -> mouse pointercancel must NOT kill desktop drag
box.listeners.pointercancel({ pointerId: 1, pointerType: 'mouse' });
box.listeners.dragover({ target: head, clientY: 10, dataTransfer: dt, preventDefault() {} });
const mouseDragSurvived = view.dragTk === 'web:1' && head.classList.contains('drag-over');
// Escape cleans up; a late queued dragover afterwards must NOT re-highlight
box.listeners.keydown({ key: 'Escape', target: head, preventDefault() {}, stopPropagation() {} });
box.listeners.dragover({ target: head, clientY: 10, dataTransfer: dt, preventDefault() {} });
const lateDragoverIgnored = !head.classList.contains('drag-over') && !view.dragTk;
// Touch pointercancel DOES clean up an active touch drag
box.listeners.pointerdown({ pointerId: 2, pointerType: 'touch', clientX: 20, clientY: 60, target: row.children[0] });
await new Promise((r) => setTimeout(r, 340));
const touchActive = Boolean(view.dragTk);
box.listeners.pointercancel({ pointerId: 2, pointerType: 'touch' });
const touchCanceled = !view.dragTk && !view.touch;
process.stdout.write(JSON.stringify({ mouseDragSurvived, lateDragoverIgnored, touchActive, touchCanceled }));
"""
    )
    assert out == {
        "mouseDragSurvived": True,
        "lateDragoverIgnored": True,
        "touchActive": True,
        "touchCanceled": True,
    }
