import { byId, setRunningUi } from './controls.js';
import { setIconText } from './icons.js';
import { syncSourceTabs } from './sidebar.js';
import { viewScrollKey } from './scroll_state.js';
import { IDS, STORAGE_KEYS, threadApiUrl, writeText } from './store.js';

export class ThreadNavigator {
  constructor(initialThread, deps) {
    this.curThread = initialThread;
    this.deps = deps;
    this.refreshSeq = 0;
    this.paletteSeq = 0;
    this.paletteRows = [];
    this.paletteQuery = '';
    this.needsGroupRefresh = false;
    this.creatingGroups = new Map();
    this.deps.model.select(initialThread);
  }

  currentSearchQuery() {
    const { doc } = this.deps;
    const desktop = byId(doc, IDS.sideSearch)?.value || '';
    const mobile = byId(doc, IDS.mSearch)?.value || '';
    return desktop || mobile;
  }

  threadsUrl(term, { ungroupedAfter = '' } = {}) {
    const { model } = this.deps;
    const qs = new URLSearchParams();
    if (model.sourceFilter) {
      qs.set('source', model.sourceFilter);
    }
    if (model.showArchived) {
      qs.set('include_archived', '1');
    }
    if (term) {
      qs.set('q', term);
    }
    if (ungroupedAfter) {
      qs.set('ungrouped_after', ungroupedAfter);
    }
    return '/api/threads?' + qs;
  }

  async refresh(query, { resetOrder = false } = {}) {
    const { model, api, palette } = this.deps;
    const seq = ++this.refreshSeq;
    const gRev = model.groupRevision || 0;
    this.needsGroupRefresh = false;
    const term = String(query ?? this.currentSearchQuery()).trim();
    try {
      const r = await api(this.threadsUrl(term));
      if (!r.ok || seq !== this.refreshSeq) {
        return;
      }
      const d = await r.json();
      if (seq !== this.refreshSeq) {
        return;
      }
      const groupChanged = (model.groupRevision || 0) !== gRev;
      if (groupChanged) {
        this.needsGroupRefresh = true;
      }
      const incoming = d.threads || [];
      if (
        !term &&
        !model.sourceFilter &&
        !(model.extraUngroupedThreads?.size)
      ) {
        this._ungroupedPageTail = this._rawUngroupedTail(incoming, model);
      }
      const ungroupedCount = incoming.filter(
        (t) => !(t.group_id || model.threadGroup?.get(t.thread_key)),
      ).length;
      if (model) {
        const hadTailPages = Boolean(model.extraUngroupedThreads?.size);
        if (term || model.sourceFilter || resetOrder) {
          model.hasMoreUngrouped = Boolean(d.has_more_ungrouped ?? false);
        } else if (d.has_more_ungrouped !== undefined) {
          model.hasMoreUngrouped = Boolean(d.has_more_ungrouped);
        } else if (!(hadTailPages && !model.hasMoreUngrouped)) {
          model.hasMoreUngrouped = ungroupedCount >= 50;
        }
      }
      const listEl = this.activeList?.();
      const scroller = this.deps.sidebar?.findScrollable?.(listEl) || listEl;
      const scrolled = Boolean((scroller?.scrollTop || 0) > 0);
      model.setThreads(
        incoming,
        term,
        groupChanged ? null : d.groups || [],
        { resetOrder, prependFresh: !scrolled },
      );
      this.syncTitlebar();
      if (palette?.isOpen?.()) {
        palette.render();
      }
      if (groupChanged) {
        this.maybeRefreshGroups();
      }
    } catch {
      return;
    }
  }

  maybeRefreshGroups() {
    if (
      this.needsGroupRefresh &&
      !this.deps.model.pendingGroupOps?.size
    ) {
      this.needsGroupRefresh = false;
      void this.refresh();
    }
  }

  async refreshPalette(query = '') {
    const { api, palette } = this.deps;
    const seq = ++this.paletteSeq;
    const term = String(query || '').trim();
    try {
      const r = await api(this.threadsUrl(term));
      const d = r.ok ? await r.json() : {};
      if (seq !== this.paletteSeq) {
        return;
      }
      this.paletteRows = d.threads || [];
      this.paletteQuery = term.toLowerCase();
      if (palette.isOpen()) {
        palette.render();
      }
    } catch {
      return;
    }
  }

  syncRunningUi(running, label) {
    const { doc, model, feed } = this.deps;
    const row = model.byKey.get(this.curThread);
    const activeId = row?.active_task_id || '';
    const settled = Boolean(feed.turns.get(activeId)?.terminal);
    const pending = Boolean(activeId) && !settled && !feed.approvalId;
    if (running || pending) {
      const fallback = (row?.last_specialist || 'main') + ' · active';
      setRunningUi(doc, true, label || fallback);
    } else if (!feed.approvalId) {
      setRunningUi(doc, false, '');
    }
  }

  syncTitlebar() {
    const { doc, model, feed } = this.deps;
    const title = model.titleFor(this.curThread);
    byId(doc, IDS.threadTitleBtn).textContent = title;
    const row = model.byKey.get(this.curThread);
    const archived = Boolean(row?.archived_at);
    const forkEl = byId(doc, 'forkOrigin');
    if (forkEl) {
      const parentKey = row?.forked_from_thread_key || '';
      forkEl.classList.toggle('hidden', !parentKey);
      if (parentKey) {
        forkEl.textContent = '分支自 ' + model.titleFor(parentKey);
        forkEl.title = '分叉自 ' + parentKey + '（点击跳转）';
        forkEl.onclick = () => this.navigate(parentKey);
      }
    }
    const archBtn = byId(doc, 'archBtn');
    if (archBtn) {
      const label = archived ? '取消归档' : '归档';
      setIconText(archBtn, 'archive', label, doc);
      archBtn.title = archived ? '取消归档当前会话' : '归档当前会话';
    }
    this.syncRunningUi(feed.activeTasks.size > 0, '');
    this.renderLists();
  }

  async forkThread(tk, anchorTaskId = '') {
    const { api, feed, model } = this.deps;
    const notify = (msg) => feed?.appendSystem?.(msg);
    const idempotencyKey =
      globalThis.crypto?.randomUUID?.() ||
      'fork-' + String(Date.now()) + '-' + Math.random().toString(16).slice(2);
    let r;
    try {
      r = await api(threadApiUrl(tk, '/fork'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          anchor_task_id: anchorTaskId,
          idempotency_key: idempotencyKey,
        }),
      });
    } catch {
      notify('分叉失败：网络错误，请重试');
      return null;
    }
    const data = await r.json().catch(() => ({}));
    if (!r.ok || !data.ok) {
      if (r.status === 409) {
        notify('当前会话正在输出，可先停止或从历史轮次分叉');
      } else if (r.status === 422) {
        notify('该轮次没有完整可配对的边界，无法从此处分叉');
      } else {
        notify('分叉失败: ' + (data.error || String(r.status)));
      }
      return null;
    }
    this._adoptForkedThread(tk, data);
    return data;
  }

  _adoptForkedThread(tk, data) {
    const { model } = this.deps;
    if (data.thread_key && !model.byKey.has(data.thread_key)) {
      const row = {
        thread_key: data.thread_key,
        title: data.title || data.thread_key,
        custom_title: data.custom_title || data.title || '',
        source: 'web',
        forked_from_thread_key: tk,
        group_id: data.group_id ?? model.byKey.get(tk)?.group_id ?? null,
        sort_order: 0,
        updated_at: new Date().toISOString(),
      };
      model.threads.unshift(row);
      model.byKey.set(data.thread_key, row);
    }
    if (data.thread_key) {
      this.navigate(data.thread_key);
      void this.refresh();
    }
  }

  async regenerateTurn(tk, taskId, model = '') {
    const { api, feed } = this.deps;
    const notify = (msg) => feed?.appendSystem?.(msg);
    const idempotencyKey =
      globalThis.crypto?.randomUUID?.() ||
      'regen-' + String(Date.now()) + '-' + Math.random().toString(16).slice(2);
    let r;
    try {
      r = await api(threadApiUrl(tk, '/regenerate'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          task_id: taskId,
          model: model || '',
          idempotency_key: idempotencyKey,
        }),
      });
    } catch {
      notify('重新生成失败：网络错误，请重试');
      return null;
    }
    const data = await r.json().catch(() => ({}));
    if (!r.ok || !data.ok) {
      if (r.status === 409) {
        notify('该轮正在运行或等待拍板，请先停止或处理后再重跑');
      } else if (r.status === 422) {
        notify('该轮次之前没有完整可配对的干净边界，无法重新生成');
      } else {
        notify('重新生成失败: ' + (data.error || String(r.status)));
      }
      return null;
    }
    this._adoptForkedThread(tk, data);
    return data;
  }

  async fetchTaskPrompt(tk, taskId) {
    const { api } = this.deps;
    const r = await api(threadApiUrl(tk, `/tasks/${encodeURIComponent(taskId)}`));
    const data = await r.json().catch(() => ({}));
    if (!r.ok || !data.ok) {
      throw new Error(data.error || String(r.status));
    }
    return String(data.prompt ?? '');
  }

  async fetchAvailableModels(tk, specialist = 'main') {
    const { api } = this.deps;
    const qs = new URLSearchParams({ specialist: specialist || 'main' });
    const r = await api(`${threadApiUrl(tk, '/model')}?${qs}`);
    const data = await r.json().catch(() => ({}));
    if (!r.ok) {
      throw new Error(data.error || String(r.status));
    }
    return Array.isArray(data.available) ? data.available : [];
  }

  async renameThread(tk, title) {
    const { api, model, feed } = this.deps;
    const r = await api(threadApiUrl(tk, '/title'), {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title }),
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok || !data.ok) {
      feed?.appendSystem(
        '重命名失败: ' + (data.error || String(r.status)),
      );
      return;
    }
    model.setCustomTitle(tk, data.custom_title || '');
    if (data.title) {
      const row = model.byKey.get(tk);
      if (row) {
        row.title = data.title;
      }
    }
    this.syncTitlebar();
  }

  activeList() {
    const { doc, isMobile } = this.deps;
    return byId(doc, isMobile?.() ? IDS.mThreadList : IDS.threadList);
  }

  renderLists() {
    const { doc, sidebar, isMobile } = this.deps;
    const mobile = Boolean(isMobile?.());
    const searchId = mobile ? IDS.mSearch : IDS.sideSearch;
    const listId = mobile ? IDS.mThreadList : IDS.threadList;
    sidebar.renderContainer(
      byId(doc, listId),
      byId(doc, searchId)?.value || '',
      (tk) => this.select(tk),
      {
        onRename: (tk, title) => this.renameThread(tk, title),
        onFork: (tk) => this.forkThread(tk),
        onToggleGroup: (gid) => this.toggleGroup(gid),
        onLoadGroup: (gid) => this.loadAllGroupThreads(gid),
        onLoadMoreUngrouped: () => this.loadMoreUngrouped(),
        onNewInGroup: (gid) => this.newSessionInGroup(gid),
        onMoveThread: (tk, gid, slot) =>
          this.moveThreadToGroup(tk, gid, slot),
        onDropNewGroup: (tk) => this.dropThreadToNewGroup(tk),
        onSortGroup: (gid) => this.sortGroupByActivity(gid),
        onCreateGroup: (name) => this.createGroup(name),
        onRenameGroup: (gid, name) => this.renameGroup(gid, name),
        onOpenThreadMenu: (tk, anchor, coords) =>
          this.deps.groupMenu?.openForThread(tk, anchor, coords),
        onOpenGroupMenu: (gid, anchor, coords) =>
          this.deps.groupMenu?.openForGroup(gid, anchor, coords),
      },
    );
  }

  async groupRequest(url, method, body) {
    const r = await this.deps.api(url, {
      method,
      headers: { 'Content-Type': 'application/json' },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok || data.ok === false) {
      throw new Error(data.error || String(r.status));
    }
    return data;
  }

  revertGroupOp(opId, isSuperseded) {
    const { model } = this.deps;
    if (isSuperseded()) {
      model.dropGroupOp(opId);
      void this.refresh();
    } else {
      model.rollbackGroupOp(opId);
      this.renderLists();
    }
  }

  async loadAllGroupThreads(gid) {
    const { api, model, sidebar } = this.deps;
    try {
      const r = await api(
        '/api/threads?group_id=' + encodeURIComponent(gid) + '&limit=200',
      );
      if (!r.ok) {
        return;
      }
      const d = await r.json();
      model.mergeGroupThreads(gid, d.threads || []);
      if (sidebar?.dragTk) {
        sidebar.rerenderNow?.(this.activeList());
      } else {
        this.renderLists();
      }
    } catch {
      return;
    }
  }

  _rawUngroupedTail(rows, model) {
    for (let i = (rows || []).length - 1; i >= 0; i -= 1) {
      const t = rows[i];
      if (
        t &&
        t.updated_at &&
        !(t.group_id || model.threadGroup?.get(t.thread_key))
      ) {
        return t;
      }
    }
    return null;
  }

  async loadMoreUngrouped() {
    const { api, model } = this.deps;
    if (this._loadingMoreUngrouped || !model.hasMoreUngrouped) {
      return;
    }
    const ungrouped = model.threads.filter(
      (t) => !model.groupOf(t.thread_key) && t.updated_at,
    );
    const boundary = this._ungroupedPageTail || ungrouped.reduce((min, t) => {
      if (!min || t.updated_at < min.updated_at) {
        return t;
      }
      if (
        t.updated_at === min.updated_at &&
        String(t.thread_key) < String(min.thread_key)
      ) {
        return t;
      }
      return min;
    }, null);
    if (!boundary) {
      model.hasMoreUngrouped = false;
      this.renderLists();
      return;
    }
    const oldest = boundary.thread_key
      ? boundary.updated_at + '|' + boundary.thread_key
      : boundary.updated_at;
    this._loadingMoreUngrouped = true;
    try {
      const r = await api(
        this.threadsUrl('', { ungroupedAfter: oldest }),
      );
      if (!r.ok) {
        return;
      }
      const d = await r.json();
      const rawTail = this._rawUngroupedTail(d.threads || [], model);
      if (rawTail) {
        this._ungroupedPageTail = rawTail;
      }
      const rows = (d.threads || []).filter(
        (t) => !model.groupOf(t.thread_key) && !model.byKey.has(t.thread_key),
      );
      model.hasMoreUngrouped = Boolean(
        d.has_more_ungrouped ?? (d.threads || []).length >= 50,
      );
      if (!rawTail) {
        model.hasMoreUngrouped = false;
      }
      model.appendUngroupedThreads?.(rows);
      this.renderLists();
    } catch {
      return;
    } finally {
      this._loadingMoreUngrouped = false;
    }
  }

  async resolveGroupId(gid) {
    const { model } = this.deps;
    const alias = model.groupAliases?.get(gid);
    if (alias) {
      return alias;
    }
    if (!gid.startsWith('tmp_')) {
      return gid;
    }
    const pending = this.creatingGroups.get(gid);
    return pending ? await pending : '';
  }

  async createGroup(name) {
    const { model, feed } = this.deps;
    const tempId = 'tmp_grp_' + String(Date.now());
    const opId = model.beginGroupOp({ kind: 'create', tempId, name }, () => {
      model.groups = model.groups.filter((g) => g.group_id !== tempId);
      model.groupById.delete(tempId);
    });
    this.renderLists();
    const task = (async () => {
      try {
        const data = await this.groupRequest('/api/groups', 'POST', { name });
        if (!data.group?.group_id) {
          throw new Error('invalid_response');
        }
        model.remapGroupId(tempId, data.group);
        model.commitGroupOp(opId);
        this.renderLists();
        this.maybeRefreshGroups();
        return data.group.group_id;
      } catch (err) {
        this.revertGroupOp(opId, () =>
          model.hasNewerGroupOp(opId, (op) => op.tempId === tempId),
        );
        feed?.appendSystem('新建分组失败: ' + (err?.message || '网络错误'));
        return '';
      } finally {
        this.creatingGroups.delete(tempId);
      }
    })();
    this.creatingGroups.set(tempId, task);
    return task;
  }

  async renameGroup(gid, name) {
    const { model, feed } = this.deps;
    const prev = model.groupById.get(gid)?.name || '';
    gid = await this.resolveGroupId(gid);
    if (!gid) {
      return;
    }
    const opId = model.beginGroupOp({ kind: 'rename', gid, name }, () => {
      const g = model.groupById.get(gid);
      if (g) {
        g.name = prev;
      }
    });
    this.renderLists();
    try {
      await this.groupRequest(
        '/api/groups/' + encodeURIComponent(gid),
        'PATCH',
        { name },
      );
      model.commitGroupOp(opId);
      this.maybeRefreshGroups();
    } catch (err) {
      this.revertGroupOp(opId, () =>
        model.hasNewerGroupOp(opId, (op) => op.gid === gid),
      );
      feed?.appendSystem('重命名分组失败: ' + (err?.message || '网络错误'));
    }
  }

  async persistCollapsed(gid, collapsed) {
    const { model } = this.deps;
    gid = await this.resolveGroupId(gid);
    if (!gid) {
      return;
    }
    try {
      await this.groupRequest(
        '/api/groups/' + encodeURIComponent(gid),
        'PATCH',
        { collapsed },
      );
      model.clearCollapsedOverride(gid);
      if (!collapsed) {
        void this.refresh();
      }
    } catch {
      model.clearCollapsedOverride(gid);
      void this.refresh();
    }
  }

  toggleGroup(gid) {
    const { model, sidebar } = this.deps;
    const listEl = this.activeList();
    const snap = sidebar?.captureListAnchor?.(listEl);
    const next = !model.isGroupCollapsed(gid);
    model.previewExpanded?.delete(gid);
    if (next) {
      model.extraGroupThreads?.delete(gid);
    }
    model.setGroupCollapsedLocal(gid, next);
    this.renderLists();
    if (!next) {
      const head = sidebar?.cacheFor?.(listEl)?.get('g:' + gid);
      sidebar?.restoreListAnchor?.(listEl, snap, head);
    } else {
      sidebar?.restoreListAnchor?.(listEl, snap);
    }
    if (gid.startsWith('tmp_')) {
      if (!next) {
        void this.refresh();
      }
      return;
    }
    void this.persistCollapsed(gid, next);
  }

  async dissolveGroup(gid) {
    const { model, feed } = this.deps;
    const prevGroups = [...model.groups];
    const prevById = new Map(model.groupById);
    const prevTG = new Map(model.threadGroup);
    const opId = model.beginGroupOp({ kind: 'dissolve', gid }, () => {
      model.groups = prevGroups;
      model.groupById = prevById;
      model.threadGroup = prevTG;
      for (const [tk, g] of prevTG) {
        const row = model.byKey.get(tk);
        if (row) {
          row.group_id = g || null;
        }
      }
    });
    this.renderLists();
    try {
      await this.groupRequest(
        '/api/groups/' + encodeURIComponent(gid),
        'DELETE',
      );
      model.commitGroupOp(opId);
      this.needsGroupRefresh = true;
      this.maybeRefreshGroups();
    } catch (err) {
      this.revertGroupOp(opId, () =>
        model.hasNewerGroupOp(
          opId,
          (op) =>
            op.gid === gid ||
            (op.kind === 'assign' && model.groupOf(op.tk) === gid),
        ),
      );
      feed?.appendSystem('解散分组失败: ' + (err?.message || '网络错误'));
    }
  }

  async dropThreadToNewGroup(tk) {
    const gid = await this.createGroup('新分组');
    if (!gid) {
      return;
    }
    await this.moveThreadToGroup(tk, gid);
    this.deps.sidebar?.beginGroupRename?.(this.activeList(), gid);
  }

  snapshotSortOrders() {
    return new Map(
      this.deps.model.threads.map((t) => [t.thread_key, t.sort_order || 0]),
    );
  }

  async sortGroupByActivity(gid) {
    const { model, feed } = this.deps;
    const prevOrders = this.snapshotSortOrders();
    const opId = model.beginGroupOp({ kind: 'sort_group', gid }, () => {
      for (const [tk, so] of prevOrders) {
        const row = model.byKey.get(tk);
        if (row) {
          row.sort_order = so;
        }
      }
    });
    this.renderLists();
    try {
      await this.groupRequest(
        '/api/groups/' + encodeURIComponent(gid) + '/sort',
        'POST',
        { by: 'activity' },
      );
      model.commitGroupOp(opId);
      this.needsGroupRefresh = true;
      this.maybeRefreshGroups();
    } catch (err) {
      this.revertGroupOp(opId, () => false);
      feed?.appendSystem('排序失败: ' + (err?.message || '网络错误'));
    }
  }

  async moveThreadToGroup(tk, gid, slot = null) {
    const { model, feed } = this.deps;
    model.pendingNewGroup?.delete(tk);
    if (
      gid &&
      (model.isGroupCollapsed(gid) || model.previewExpanded?.has(gid))
    ) {
      model.setGroupCollapsedLocal(gid, false);
      if (!gid.startsWith('tmp_')) {
        void this.persistCollapsed(gid, false);
      }
    }
    const prevTG = new Map(model.threadGroup);
    const prevCounts = new Map(
      model.groups.map((g) => [
        g.group_id,
        { thread_count: g.thread_count, total_count: g.total_count },
      ]),
    );
    const prevRowGid = model.byKey.get(tk)?.group_id ?? null;
    const prevOrders = this.snapshotSortOrders();
    const op = {
      kind: 'assign',
      tk,
      gid,
      targetKey: slot?.targetKey || null,
      position: slot?.position || 'before',
    };
    const opId = model.beginGroupOp(op, () => {
      model.threadGroup = prevTG;
      const row = model.byKey.get(tk);
      if (row) {
        row.group_id = prevRowGid;
      }
      for (const [key, so] of prevOrders) {
        const item = model.byKey.get(key);
        if (item) {
          item.sort_order = so;
        }
      }
      for (const [id, counts] of prevCounts) {
        const g = model.groupById.get(id);
        if (g) {
          Object.assign(g, counts);
        }
      }
    });
    this.renderLists();
    try {
      await this.groupRequest(threadApiUrl(tk, '/group'), 'PUT', {
        group_id: gid || null,
        ...(slot?.targetKey
          ? {
              target_thread_key: slot.targetKey,
              position: slot.position || 'before',
            }
          : {}),
      });
      model.commitGroupOp(opId);
      this.needsGroupRefresh = true;
      this.maybeRefreshGroups();
      return true;
    } catch (err) {
      this.revertGroupOp(opId, () =>
        model.hasNewerGroupOp(opId, (op) => op.tk === tk),
      );
      feed?.appendSystem('移动到分组失败: ' + (err?.message || '网络错误'));
      return false;
    }
  }

  newSessionInGroup(gid) {
    const { model } = this.deps;
    const tk = 'web:' + String(Date.now());
    model.noteNewThreadInGroup(tk, gid);
    this.deps.groupMenu?.close({ restoreFocus: false });
    this.renderLists();
    if (!gid.startsWith('tmp_')) {
      void this.persistCollapsed(gid, false);
    }
    this.select(tk);
  }

  async flushPendingGroup(tk) {
    const { model } = this.deps;
    const gid = model.pendingNewGroup?.get(tk);
    if (!gid) {
      return;
    }
    model.clearPendingNewThread(tk);
    await this.moveThreadToGroup(tk, gid);
  }

  select(tk) {
    this.navigate(tk);
    this.deps.setMobilePage('chat');
    this.deps.composer.focus();
  }

  selectSource(src) {
    this.deps.model.setSource(src);
    syncSourceTabs(this.deps.doc, src);
    void this.refresh();
  }

  navigate(tk) {
    const target = '#' + encodeURIComponent(tk);
    if (location.hash === target) {
      this.open(tk);
      return;
    }
    location.hash = target;
  }

  async loadEarlier(beforeTurn) {
    const { api, feed } = this.deps;
    const tk = this.curThread;
    const url =
      threadApiUrl(tk, '/history?turn_limit=0&before_turn=') +
      encodeURIComponent(beforeTurn);
    const r = await api(url);
    if (!r.ok || tk !== this.curThread) {
      return;
    }
    const data = await r.json();
    const feedEl = byId(this.deps.doc, 'feed');
    const scroller = feed.scroller;
    const snap = scroller?.captureAnchor?.();
    const prevHeight = feedEl ? feedEl.scrollHeight : 0;
    const prevTop = feedEl ? feedEl.scrollTop : 0;
    feed.applyHistory(data.turns || [], data.events || [], {
      hasMoreTurns: Boolean(data.has_more_turns),
      onLoadEarlier: (tid) => this.loadEarlier(tid),
      preserveScroll: true,
    });
    if (snap) {
      scroller.restoreAnchor(snap);
    } else if (feedEl) {
      const nextTop = prevTop + (feedEl.scrollHeight - prevHeight);
      if (scroller?.runProgrammatic) {
        scroller.runProgrammatic(() => {
          feedEl.scrollTop = nextTop;
        });
      } else {
        feedEl.scrollTop = nextTop;
      }
    }
  }

  sessionHandlers() {
    const { doc, feed, session, agentBar } = this.deps;
    return {
      onHistory: (data) => {
        this.deps.onHistory?.(data);
        feed.setConnectionNotice?.('');
        feed.reset();
        this.deps.onExecutionMode?.(data.execution_mode || 'normal');
        if (agentBar) {
          agentBar.load(data);
        }
        session.noteSeq(data.latest_seq || 0);
        for (const ev of data.events || []) {
          session.noteSeq(ev.seq);
        }
        feed.applyHistory(data.turns, data.events, {
          hasMoreTurns: Boolean(data.has_more_turns),
          onLoadEarlier: (tid) => this.loadEarlier(tid),
        });
      },
      onEvent: (ev) => {
        if (ev.kind === 'state_sync' && ev.payload?.execution_mode) {
          this.deps.onExecutionMode?.(ev.payload.execution_mode);
        }
        if (ev.kind === 'title_updated') {
          const tk = ev.thread_key || this.curThread;
          const row = this.deps.model.byKey.get(tk);
          this.deps.model.setCustomTitle(
            tk,
            ev.payload?.custom_title || '',
          );
          if (row && ev.payload?.title) {
            row.title = ev.payload.title;
          }
          this.deps.sidebar?.updateThreadTitle?.(tk);
          this.syncTitlebar();
          return;
        }
        if (agentBar) {
          agentBar.applyEvent(ev);
        }
        feed.applyEvent(ev);
        this.deps.onEvent?.(ev);
      },
      onConnState: (text) => {
        if (text === 'live') {
          feed.setConnectionNotice?.('');
        }
        byId(doc, IDS.connState).textContent = text;
        const mobile = byId(doc, 'mConnState');
        if (mobile) {
          mobile.textContent = text;
        }
      },
      onError: (msg) => feed.setConnectionNotice?.(msg),
    };
  }

  pruneAbandonedGroupThread(prevTk, nextTk) {
    const { model, composer } = this.deps;
    if (!model.pendingNewGroup?.size) {
      return;
    }
    let pruned = false;
    for (const tk of [...model.pendingNewGroup.keys()]) {
      if (tk === nextTk) {
        continue;
      }
      const drafts = composer?.drafts;
      const hasDraft = Boolean(
        drafts?.saved?.get(tk)?.trim() || drafts?.failed?.get(tk)?.trim(),
      );
      const hasAtts = Boolean(
        composer?.attachmentsFor?.(tk)?.length ||
          composer?.pendingUploadCount?.(tk),
      );
      if (!hasDraft && !hasAtts) {
        model.discardPendingNewThread(tk);
        pruned = true;
      }
    }
    if (pruned) {
      this.renderLists();
    }
  }

  open(tk) {
    const { feed, session, composer, model, agentBar } = this.deps;
    const prevTk = this.curThread;
    if (
      tk === prevTk &&
      this._openedTk === tk &&
      session?.threadKey === tk
    ) {
      return Promise.resolve();
    }
    feed.setViewKey?.(viewScrollKey(tk, agentBar?.focus || 'main'));
    this._openedTk = tk;
    this.curThread = tk;
    this.deps.onThreadChanged?.(tk);
    writeText(STORAGE_KEYS.lastThread, tk);
    model.select(tk);
    const targetHash = '#' + encodeURIComponent(tk);
    if (location.hash !== targetHash) {
      history.replaceState(null, '', targetHash);
    }
    this.deps.onThreadWillOpen?.(tk);
    feed.reset();
    if (agentBar) {
      agentBar.reset(tk);
    }
    this.deps.onThreadOpen?.(tk);
    this.syncTitlebar();
    composer.activateThread(tk);
    this.pruneAbandonedGroupThread(prevTk, tk);
    return session.open(tk, this.sessionHandlers());
  }

  newSession() {
    this.deps.palette.close();
    this.deps.setMobilePage('chat');
    this.navigate('web:' + String(Date.now()));
    this.deps.composer.focus();
  }
}
