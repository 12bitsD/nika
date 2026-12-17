import { byId, setRunningUi } from './controls.js';
import { setIconText } from './icons.js';
import { syncSourceTabs } from './sidebar.js';
import { viewScrollKey } from './scroll_state.js';
import { DEFAULT_FOCUS, isSameOpenSession } from './session_state.js';
import {
  IDS,
  STORAGE_KEYS,
  threadActivity,
  threadApiUrl,
  writeText,
} from './store.js';
import { threadStore } from './thread_store.js';

const ACTIVITY_ACTIVE_MS = 4000;
const ACTIVITY_IDLE_MS = 15000;
const ACTIVITY_SSE_DEBOUNCE_MS = 350;
const RECONCILE_DEBOUNCE_MS = 250;
const RECONCILE_MIN_INTERVAL_MS = 5000;
const WAKE_RECONCILE_MS = 15000;

export class ThreadNavigator {
  constructor(initialThread, deps) {
    this.curThread = initialThread;
    this.deps = deps;
    this.refreshSeq = 0;
    this.reqGen = 0;
    this.paletteSeq = 0;
    this.paletteRows = [];
    this.paletteQuery = '';
    this.needsGroupRefresh = false;
    this.creatingGroups = new Map();
    this.activityTimer = null;
    this.activityDebounce = null;
    this.activitySeq = 0;
    this.activityInFlight = false;
    this.activityDirty = false;
    this.sseActivitySeq = 0;
    this.sseWasRetry = false;
    this.connLive = false;
    this.hiddenAt = 0;
    this.reconcileTimer = null;
    this.reconcileInFlight = false;
    this.reconcileDirty = false;
    this.reconcileOnLive = false;
    this.lastReconcileAt = 0;
    this.reconcileSeq = 0;
    this.threadSseStamp = new Map();
    this.renderedEpoch = '';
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
    const startStamp = threadStore.stamp;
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
      const mergedThreads = threadStore.mergeThreads(d, {
        rows: model.byKey?.values?.(),
        startStamp,
        preserveMissing: !term && !model.sourceFilter && !model.showArchived,
      });
      if (mergedThreads.dropped) {
        return;
      }
      const incoming = mergedThreads.threads;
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
      const curRow = model.byKey.get(this.curThread);
      if (curRow) this.deps.composer?.syncThreadMeta?.(this.curThread, curRow);
      if (palette?.isOpen?.()) {
        palette.render();
      }
      if (groupChanged) {
        this.maybeRefreshGroups();
      }
      this.scheduleActivitySync();
    } catch {
      return;
    }
  }

  isDocHidden() {
    const { doc } = this.deps;
    return Boolean(doc?.hidden || doc?.visibilityState === 'hidden');
  }

  hasLiveActivity() {
    const { model } = this.deps;
    for (const row of model.byKey.values()) {
      if (row?.archived_at) {
        continue;
      }
      const act = threadActivity(row);
      if (act.running > 0 || act.queued > 0) {
        return true;
      }
    }
    return false;
  }

  scheduleActivitySync() {
    if (this.activityTimer !== null) {
      clearTimeout(this.activityTimer);
      this.activityTimer = null;
    }
    if (this.isDocHidden() || !this.deps.model.byKey.size) {
      return;
    }
    const delay = this.hasLiveActivity() ? ACTIVITY_ACTIVE_MS : ACTIVITY_IDLE_MS;
    this.activityTimer = setTimeout(() => {
      this.activityTimer = null;
      void this.refreshActivity();
    }, delay);
    this.activityTimer?.unref?.();
  }

  scheduleActivityRefreshSoon() {
    if (this.activityDebounce !== null || this.isDocHidden()) {
      return;
    }
    this.activityDebounce = setTimeout(() => {
      this.activityDebounce = null;
      void this.refreshActivity();
    }, ACTIVITY_SSE_DEBOUNCE_MS);
    this.activityDebounce?.unref?.();
  }

  handleVisibility() {
    if (this.isDocHidden()) {
      this.hiddenAt = Date.now();
      if (this.activityTimer !== null) {
        clearTimeout(this.activityTimer);
        this.activityTimer = null;
      }
      if (this.activityDebounce !== null) {
        clearTimeout(this.activityDebounce);
        this.activityDebounce = null;
      }
      if (this.reconcileTimer !== null) {
        clearTimeout(this.reconcileTimer);
        this.reconcileTimer = null;
      }
      return;
    }
    const awayMs = this.hiddenAt ? Math.max(0, Date.now() - this.hiddenAt) : 0;
    this.hiddenAt = 0;
    void this.refreshActivity();
    if (!this.connLive) {
      this.reconcileOnLive = true;
    } else if (awayMs >= WAKE_RECONCILE_MS) {
      this.scheduleReconcile();
    }
  }

  scheduleReconcile() {
    const { api, feed } = this.deps;
    if (typeof api !== 'function' || !feed?.domReady || this.isDocHidden()) {
      return;
    }
    if (!this.connLive) {
      this.reconcileOnLive = true;
      return;
    }
    if (this.reconcileInFlight) {
      this.reconcileDirty = true;
      return;
    }
    if (this.reconcileTimer !== null) {
      return;
    }
    const elapsed = Date.now() - this.lastReconcileAt;
    const wait = Math.max(
      RECONCILE_DEBOUNCE_MS,
      RECONCILE_MIN_INTERVAL_MS - elapsed,
    );
    this.reconcileTimer = setTimeout(() => {
      this.reconcileTimer = null;
      void this.reconcileHistory();
    }, wait);
    this.reconcileTimer?.unref?.();
  }

  async reconcileHistory() {
    const { api, feed, session, agentBar, model } = this.deps;
    const tk = this.curThread;
    if (
      !tk ||
      typeof api !== 'function' ||
      !feed?.domReady ||
      this.isDocHidden() ||
      !this.connLive
    ) {
      return;
    }
    if (this.reconcileInFlight) {
      this.reconcileDirty = true;
      return;
    }
    this.reconcileInFlight = true;
    this.lastReconcileAt = Date.now();
    const reqSeq = this.reconcileSeq;
    const startStamp = threadStore.stamp;
    const baseLifecycleSeq = agentBar?.lifecycleSeq || 0;
    try {
      const r = await api(threadApiUrl(tk, '/history'), {
        headers: { 'Cache-Control': 'no-cache' },
      });
      if (!r?.ok || reqSeq !== this.reconcileSeq || tk !== this.curThread || this.isDocHidden()) {
        return;
      }
      const data = await r.json();
      if (reqSeq !== this.reconcileSeq || tk !== this.curThread || this.isDocHidden()) {
        return;
      }
      const merged = threadStore.mergeHistoryActivity(tk, data, {
        row: model?.byKey?.get?.(tk),
        startStamp,
      });
      if (merged.dropped) {
        return;
      }
      if (merged.epochChanged) {
        // mergeHistoryActivity adopted the new epoch; route through the
        // existing full reload so session/feed/agentBar reset cleanly.
        void this.refresh();
        void this.reloadCurrent();
        return;
      }
      const histSeq = Number(data?.activity_seq ?? data?.latest_seq) || 0;
      session?.noteSeq?.(data.latest_seq || 0);
      for (const ev of data.events || []) {
        session?.noteSeq?.(ev.seq);
      }
      if (data?.thread?.thread_key) {
        threadStore.bindRows([data.thread]);
        model?.applyHistoryThread?.(data.thread);
      }
      if (
        agentBar &&
        agentBar.threadKey === tk &&
        Array.isArray(data.agents) &&
        (agentBar.lifecycleSeq || 0) === baseLifecycleSeq
      ) {
        agentBar.refreshAgents(data.agents, histSeq);
      }
      feed.reconcileHistory?.(data, {
        onLoadEarlier: (tid) => this.loadEarlier(tid),
      });
      if (data?.thread_activity && merged.applied) {
        this.syncRunningUi(feed.activeTasks.size > 0, '');
        if (!this.deps.sidebar?.dragTk) {
          this.renderLists();
        }
      }
    } catch {
      // Keep current state on transient reconcile errors; SSE remains live.
    } finally {
      this.reconcileInFlight = false;
      if (this.reconcileDirty) {
        this.reconcileDirty = false;
        this.scheduleReconcile();
      }
    }
  }

  applySseActivity(tk, detail, seq = 0) {
    const row = this.deps.model.byKey?.get?.(tk);
    this.sseActivitySeq += 1;
    this.threadSseStamp.set(tk, this.sseActivitySeq);
    const accepted = threadStore.applySseActivity(tk, detail, { seq, row });
    if (!accepted) {
      return;
    }
    const changed = threadStore.lastActivityChanged;
    if (changed) {
      if (tk === this.curThread) {
        this.syncRunningUi(this.deps.feed.activeTasks.size > 0, '');
      }
      if (!this.deps.sidebar?.dragTk) {
        this.renderLists();
      }
    }
    this.scheduleActivitySync();
  }

  noteSseLifecycle(tk, seq = 0) {
    this.sseActivitySeq += 1;
    this.threadSseStamp.set(tk, this.sseActivitySeq);
    threadStore.noteLifecycle(tk, seq);
    this.scheduleActivityRefreshSoon();
  }

  async refreshAgents(tk, baseLifecycleSeq, reqGen = this.reqGen) {
    const { api, agentBar } = this.deps;
    if (!tk || !agentBar || typeof api !== 'function') {
      return;
    }
    const stamp = baseLifecycleSeq ?? (agentBar.lifecycleSeq || 0);
    const reqSeq = (agentBar.agentsReqSeq = (agentBar.agentsReqSeq || 0) + 1);
    try {
      const r = await api(
        threadApiUrl(tk, '/panels'),
        { headers: { 'Cache-Control': 'no-cache' } },
      );
      if (!r.ok || tk !== this.curThread) {
        return;
      }
      const d = await r.json();
      if (
        tk === this.curThread &&
        reqGen === this.reqGen &&
        (agentBar.agentsReqSeq || 0) === reqSeq &&
        (agentBar.lifecycleSeq || 0) === stamp
      ) {
        if (Array.isArray(d?.agents)) {
          agentBar.refreshAgents(d.agents, Number(d?.activity_seq) || 0);
        }
        if (Array.isArray(d?.dispatch_tasks)) {
          this.deps.feed?.applyDispatchBoardTasks?.(d.dispatch_tasks);
        }
        if (d?.thread_activity) {
          this.applySseActivity(tk, d.thread_activity, Number(d?.latest_seq) || 0);
        }
        if (d?.execution_mode) {
          this.deps.onExecutionMode?.(d.execution_mode);
        }
      }
    } catch {
      // Keep last known agent presence on transient errors.
    }
  }

  async refreshActivity() {
    const { model, api, sidebar } = this.deps;
    if (this.isDocHidden() || !model.byKey.size) {
      return;
    }
    if (this.activityInFlight) {
      this.activityDirty = true;
      return;
    }
    this.activityInFlight = true;
    const seq = ++this.activitySeq;
    const startStamp = threadStore.stamp;
    const base = this.threadsUrl(this.currentSearchQuery());
    const url = base + (base.includes('?') ? '&' : '?') + 'fields=activity';
    try {
      const r = await api(url);
      if (!r.ok || seq !== this.activitySeq || this.isDocHidden()) {
        return;
      }
      const d = await r.json();
      if (seq !== this.activitySeq || this.isDocHidden()) {
        return;
      }
      const merged = threadStore.mergeSlimActivity(d, {
        rows: model.byKey.values(),
        startStamp,
      });
      if (merged.dropped) {
        return;
      }
      let changed = merged.changed.size > 0;
      if (merged.epochChanged) {
        void this.refresh();
        void this.reloadCurrent();
      }
      const derivedGroups = new Map();
      for (const row of model.byKey.values()) {
        if (!row?.group_id || row.archived_at) {
          continue;
        }
        const act = threadActivity(row);
        if (act.state !== 'idle') {
          derivedGroups.set(
            row.group_id,
            (derivedGroups.get(row.group_id) || 0) + 1,
          );
        }
      }
      for (const g of model.groups || []) {
        const next = derivedGroups.get(g.group_id) || 0;
        if ((g.active_count || 0) !== next) {
          g.active_count = next;
          changed = true;
        }
      }
      if (changed && !sidebar?.dragTk) {
        this.syncRunningUi(this.deps.feed.activeTasks.size > 0, '');
        this.renderLists();
      }
    } catch {
      // Keep last known presence on transient errors.
    } finally {
      this.activityInFlight = false;
      if (this.activityDirty && !this.isDocHidden()) {
        this.activityDirty = false;
        void this.refreshActivity();
        return;
      }
      this.activityDirty = false;
      if (seq === this.activitySeq) {
        this.scheduleActivitySync();
      }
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

  syncRunningUi(running, label, ctx = {}) {
    const { doc, model, feed } = this.deps;
    const row = model.byKey.get(this.curThread);
    const activeId = row?.active_task_id || '';
    const settled = Boolean(feed.turns.get(activeId)?.terminal);
    const pending = Boolean(activeId) && !settled && !feed.approvalId;
    const act = threadActivity(row);
    const state = row?.activity_state || '';
    const cardRunning = state === 'running';
    const cardQueued = state === 'queued' && act.queued > 0;
    const runningTasks =
      ctx.runningTasks ||
      (act.running > 0 || act.queued > 0
        ? [
            ...Array.from({ length: act.running }, (_, i) => ({
              taskId: `__card_r_${i}`,
              specialist: act.specs[i] || act.specs[0] || 'main',
              parentTaskId: '',
              status: 'running',
            })),
            ...Array.from({ length: act.queued }, (_, i) => ({
              taskId: `__card_q_${i}`,
              specialist: act.specs[act.running + i] || act.specs[0] || 'main',
              parentTaskId: '',
              status: 'queued',
            })),
          ]
        : null);
    const uiCtx = {
      ...(runningTasks ? { ...ctx, runningTasks } : ctx),
      runningSuffix: this.deps.runningSuffix?.() || '',
    };
    if (running || pending || cardRunning) {
      const specs = act.specs.filter(Boolean);
      const fallback = specs.length
        ? specs.join(',') + ' · running'
        : (row?.last_specialist || 'main') + ' · active';
      setRunningUi(doc, true, label || fallback, uiCtx);
    } else if (cardQueued && !feed.approvalId) {
      setRunningUi(doc, true, `排队 ${act.queued} · queued`, uiCtx);
    } else {
      setRunningUi(doc, false, '', uiCtx);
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
    if (typeof feed.syncRunning === 'function') {
      feed.syncRunning();
    }
    if (!feed.activeTasks.size && !(feed.waitingTasks?.size)) {
      this.syncRunningUi(false, '');
    }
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
    const row = model.byKey.get(tk);
    threadStore.applyTitle(tk, data, { row });
    model.setCustomTitle(tk, data.custom_title || '');
    if (data.title && row) {
      row.title = data.title;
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
    const oldestOrd = Number(feed?.historyMeta?.oldest_ordinal);
    const hasOrdinal = Number.isFinite(oldestOrd) && oldestOrd > 0;
    if (!tk || (!beforeTurn && !hasOrdinal)) {
      return;
    }
    const sessionGen = this.deps.session?.generation;
    const query = hasOrdinal
      ? '/history?turn_limit=40&before_ordinal=' + String(oldestOrd)
      : '/history?turn_limit=40&before_turn=' + encodeURIComponent(beforeTurn || '');
    const r = await api(threadApiUrl(tk, query));
    if (!r.ok || tk !== this.curThread) {
      return;
    }
    const data = await r.json();
    const activeDbEpoch = String(this.deps.session?.epoch || '');
    const respDbEpoch = String(data?.epoch || '');
    const activeThreadEpoch = String(
      this.renderedThreadEpoch || this.deps.session?.threadEpoch || '',
    );
    const respThreadEpoch = String(data?.thread_epoch || '');
    if (
      tk !== this.curThread
      || (
        sessionGen !== undefined
        && this.deps.session?.generation !== sessionGen
      )
      || (activeDbEpoch && respDbEpoch && respDbEpoch !== activeDbEpoch)
      || (activeThreadEpoch && respThreadEpoch && respThreadEpoch !== activeThreadEpoch)
    ) {
      return;
    }
    feed.cancelCacheCatchUp?.();
    const byteHint = Number(r.headers?.get?.('content-length')) || 0;
    this.deps.session?.prependEarlier?.(tk, data, byteHint);
    const feedEl = byId(this.deps.doc, 'feed');
    const scroller = feed.scroller;
    const snap = scroller?.captureAnchor?.();
    const prevHeight = feedEl ? feedEl.scrollHeight : 0;
    const prevTop = feedEl ? feedEl.scrollTop : 0;
    const resolvedOldest = Number(data.oldest_ordinal ?? data.window_start_ordinal ?? oldestOrd) || 0;
    feed.applyHistory(data.turns || [], data.events || [], {
      hasMoreTurns: Boolean(data.has_more_turns),
      lastReadSeq: Number(data.last_read_seq) || 0,
      onLoadEarlier: (tid) => this.loadEarlier(tid),
      preserveScroll: true,
      historicalOnly: true,
      oldest_ordinal: resolvedOldest,
    });
    if (Number.isFinite(Number(data.oldest_ordinal))) {
      feed.historyMeta = { ...(feed.historyMeta || {}), oldest_ordinal: Number(data.oldest_ordinal) };
    }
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
    const tk = this.curThread;
    const baseGen = threadStore.localGen(tk);
    const baseSeq = threadStore.threadSeq(tk);
    const baseStamp = threadStore.threadStamp(tk);
    const startStamp = threadStore.stamp;
    const applyFull = (data, { fromSnapshot = false, meta = {} } = {}) => {
        if (meta.missing) {
          this.renderedEpoch = '';
          session.close();
          feed?.reset?.();
          agentBar?.reset?.(tk);
          feed?.setConnectionNotice?.(
            '历史加载失败: ' + String(meta.status || 404),
          );
          return;
        }
        if (!meta.revalidate) {
          this.deps.onHistory?.(data);
        }
        if (data?.thread?.thread_key) {
          threadStore.bindRows([data.thread]);
          this.deps.model.applyHistoryThread?.(data.thread);
          if (data.thread.thread_key === this.curThread) {
            this.syncTitlebar();
          }
        }
        // threadStore.epoch is the global DB identity (from /api/threads);
        // /history also carries a per-thread epoch for snapshot SWR. Never feed
        // the per-thread UUID into the global store or it wipes sidebar state.
        const globalEpoch = data?.epoch;
        const ep = String(globalEpoch || '');
        const te = String(data?.thread_epoch || data?.threadEpoch || '');
        const viewEpochChanged = Boolean(
          ep && this.renderedEpoch && ep !== this.renderedEpoch,
        );
        const sessionEpochChanged = Boolean(
          ep && session?.epoch && ep !== session.epoch,
        );
        const threadEpochChanged = Boolean(
          te && this.renderedThreadEpoch && te !== this.renderedThreadEpoch,
        );
        const epChanged = Boolean(
          globalEpoch
          && threadStore.epoch
          && globalEpoch !== threadStore.epoch
          && !threadStore.retiredEpochs.has(globalEpoch),
        );
        const histSeq = Number(data?.activity_seq ?? data?.latest_seq) || 0;
        const serverLatest = Number(data?.latest_seq ?? data?.latestSeq) || 0;
        const coldStartEmpty = !feed.domReady && !(feed.turns?.size > 0);
        const optimisticSend = threadStore.localGen(tk) !== baseGen;
        const liveChatSeqAdvanced = threadStore.threadSeq(tk) > Math.max(baseSeq, histSeq);
        const sidebarStampMoved = threadStore.threadStamp(tk) > baseStamp;
        const hasNewerLive = !epChanged && !viewEpochChanged && (
          optimisticSend
          || liveChatSeqAdvanced
          || (!coldStartEmpty && sidebarStampMoved)
        );
        const merged = threadStore.mergeHistoryActivity?.(tk, data, {
          row: this.deps.model.byKey?.get?.(tk),
          startStamp: hasNewerLive ? -1 : startStamp,
        });
        if (merged?.dropped) {
          return;
        }
        if (data?.thread_activity && merged?.applied) {
          if (tk === this.curThread) {
            this.syncRunningUi?.(this.deps.feed.activeTasks?.size > 0, '');
          }
          if (!this.deps.sidebar?.dragTk) {
            this.renderLists();
          }
        }
        feed?.setConnectionNotice?.('');
        this.deps.onExecutionMode?.(data.execution_mode || 'normal');
        if (
          meta.revalidate
          && !viewEpochChanged
          && !epChanged
          && !sessionEpochChanged
          && !threadEpochChanged
        ) {
          const liveSeq = Number(session?.lastSeq) || 0;
          const sameAgentThread = (
            !agentBar?.threadKey || agentBar.threadKey === tk
          );
          if (agentBar && sameAgentThread && histSeq > liveSeq) {
            if (
              Array.isArray(data.agents)
              && typeof agentBar.applyAgentsSnapshot === 'function'
            ) {
              agentBar.applyAgentsSnapshot(data.agents, histSeq);
            } else if (!agentBar.threadKey) {
              agentBar.load(data);
            }
            void this.refreshAgents(tk, agentBar.lifecycleSeq || 0);
          }
          if (feed?.domReady && liveSeq >= serverLatest) {
            session.noteSeq(serverLatest);
            if (feed?.historyMeta) {
              feed.historyMeta.lastReadSeq = Number(data.last_read_seq) || 0;
            }
            feed?.hooks?.onHistoryRendered?.(false);
            feed?.finishCacheCatchUp?.();
            return;
          }
          if (feed?.domReady && liveSeq < serverLatest) {
            this.renderedEpoch = ep || this.renderedEpoch;
            this.renderedThreadEpoch = te || this.renderedThreadEpoch;
            feed.applyHistory(data.turns || [], data.events || [], {
              hasMoreTurns: Boolean(meta.hasMoreTurns ?? data.has_more_turns),
              lastReadSeq: Number(data.last_read_seq) || 0,
              onLoadEarlier: (tid) => this.loadEarlier(tid),
              preserveScroll: true,
              historicalOnly: true,
              backfillOpen: true,
            });
            if (feed.pendingCacheCatchUp) {
              feed.catchUpTargetSeq = Math.max(
                Number(feed.catchUpTargetSeq) || 0,
                serverLatest,
              );
            } else {
              feed.finishCacheCatchUp?.();
            }
            return;
          }
        }
        if (viewEpochChanged || epChanged || sessionEpochChanged) {
          session.noteEpoch?.(ep);
        }
        session.noteSeq(serverLatest);
        for (const ev of data.events || []) {
          session.noteSeq(ev.seq);
        }
        const oldestOrd = Number(
          data.oldest_ordinal ?? data.oldestOrdinal ?? data.window_start_ordinal,
        ) || 0;
        const lastRead = Number(data.last_read_seq ?? data.lastReadSeq) || 0;
        if (hasNewerLive && !fromSnapshot) {
          this.renderedEpoch = ep || this.renderedEpoch;
          // Optimistic send or live SSE arrived while /history was in flight:
          // backfill older turns without wiping optimistic/live state.
          if (agentBar) {
            if (agentBar.threadKey !== tk) {
              if (agentBar.threadKey) {
                agentBar.reset(tk);
              }
              agentBar.load(data, tk);
            } else if (Array.isArray(data.agents) && data.agents.length) {
              agentBar.refreshAgents(data.agents, histSeq);
            }
          }
          feed.applyHistory(data.turns || [], data.events || [], {
            hasMoreTurns: Boolean(data.has_more_turns ?? data.hasMoreTurns),
            lastReadSeq: lastRead,
            oldest_ordinal: oldestOrd,
            onLoadEarlier: (tid) => this.loadEarlier(tid),
            preserveScroll: Boolean(feed.domReady),
            historicalOnly: true,
            backfillOpen: true,
          });
          if (meta.fromCache || fromSnapshot) {
            feed.beginCacheCatchUp?.();
          }
          return;
        }
        this.renderedEpoch = ep;
        this.renderedThreadEpoch = te;
        // Single reset per open: skip if open() already cleared an empty feed.
        if (feed.domReady || feed.turns?.size > 0) {
          feed.reset();
        }
        if (fromSnapshot && Number(data.scrollTop) > 0) {
          const savedScroll = { top: Number(data.scrollTop), mode: 'READING' };
          feed.scrollCache?.set?.(viewScrollKey(tk, DEFAULT_FOCUS), savedScroll);
          if (agentBar?.focus && agentBar.focus !== DEFAULT_FOCUS) {
            feed.scrollCache?.set?.(viewScrollKey(tk, agentBar.focus), savedScroll);
          }
        }
        if (agentBar) {
          if (agentBar.threadKey && agentBar.threadKey !== tk) {
            agentBar.reset(tk);
          }
          if (Array.isArray(data.agents) && data.agents.length) {
            agentBar.load(data, tk);
          } else if (agentBar.threadKey !== tk) {
            agentBar.load({ ...data, agents: [] }, tk);
          }
        }
        const anchorRestore = Boolean(
          fromSnapshot && data.scrollAnchor?.mode === 'READING' && data.scrollAnchor?.taskId,
        );
        feed.applyHistory(data.turns || [], data.events || [], {
          hasMoreTurns: Boolean(data.has_more_turns ?? data.hasMoreTurns),
          lastReadSeq: lastRead,
          oldest_ordinal: oldestOrd,
          preserveScroll: anchorRestore,
          heightByTaskId: data.heightByTaskId || {},
          onLoadEarlier: (tid) => this.loadEarlier(tid),
        });
        if (anchorRestore) {
          feed.domReady = true;
          feed.restoreSnapshotScroll?.(data, Number(data.scrollTop) || 0);
        }
        if (meta.fromCache || fromSnapshot) {
          feed.beginCacheCatchUp?.();
        }
    };
    return {
      onThreadMeta: (data) => {
        this.deps.composer?.syncThreadMeta?.(this.curThread, data);
      },
      onHistory: (data, meta = {}) => applyFull(data, { meta }),
      onSnapshot: (snap) => applyFull(snap, { fromSnapshot: true, meta: { fromCache: true } }),
      onSyncReset: (data) => applyFull(data, { meta: { revalidate: true } }),
      onSyncDelta: (data, deltaMeta) => {
        if (tk !== this.curThread) return;
        session.noteSeq(data.latest_seq || 0);
        feed.applySyncDelta?.(data, deltaMeta);
      },
      onSyncUnchanged: (data) => {
        if (tk !== this.curThread) return;
        session.noteSeq(data.latest_seq || 0);
        if (data.last_read_seq && feed.historyMeta) {
          feed.historyMeta.lastReadSeq = Number(data.last_read_seq) || 0;
        }
      },
      onCacheSave: (snap) => {
        if (tk === this.curThread && feed.domReady && feed.feedEl) {
          snap.scrollTop = feed.feedEl.scrollTop || 0;
          const meta = feed.captureSnapshotMeta?.();
          if (meta) {
            if (meta.heightByTaskId && Object.keys(meta.heightByTaskId).length) {
              snap.heightByTaskId = { ...(snap.heightByTaskId || {}), ...meta.heightByTaskId };
            }
            if (meta.scrollAnchor) {
              snap.scrollAnchor = meta.scrollAnchor;
            }
          }
        }
      },
      onRevalidateSettled: () => {
        feed?.finishCacheCatchUp?.();
      },
      onEvent: (ev) => {
        if (
          feed?.pendingCacheCatchUp
          && feed.catchUpTargetSeq
          && (Number(session?.lastSeq) || 0) >= feed.catchUpTargetSeq
        ) {
          feed.finishCacheCatchUp?.();
        }
        const evTk = ev.thread_key || this.curThread;
        threadStore.applySseEvent(evTk, ev, {
          row: this.deps.model.byKey?.get?.(evTk),
        });
        if (ev.kind === 'state_sync' && ev.payload?.execution_mode) {
          this.deps.onExecutionMode?.(ev.payload.execution_mode);
        }
        if (ev.kind === 'title_updated') {
          const row = this.deps.model.byKey.get(evTk);
          this.deps.model.setCustomTitle(
            evTk,
            ev.payload?.custom_title || '',
          );
          if (row && ev.payload?.title) {
            row.title = ev.payload.title;
          }
          this.deps.sidebar?.updateThreadTitle?.(evTk);
          this.syncTitlebar();
          return;
        }
        if (agentBar) {
          agentBar.applyEvent(ev);
        }
        feed.applyEvent(ev);
        this.deps.onEvent?.(ev);
        const p = ev.payload || {};
        if (p.thread_activity) {
          this.applySseActivity(this.curThread, p.thread_activity, ev.seq);
        } else if (
          ev.kind === 'task_started' ||
          ev.kind === 'final' ||
          ev.kind === 'agent_report' ||
          ev.kind === 'error' ||
          ev.kind === 'need_decision' ||
          (ev.kind === 'state_sync' &&
            p.state !== 'switched' &&
            p.state !== 'notice')
        ) {
          this.noteSseLifecycle(this.curThread, ev.seq);
        }
        this.deps.onUnreadEvent?.(this.curThread, ev, feed);
      },
      onConnState: (text) => {
        const isLive = text === 'live';
        this.connLive = isLive;
        feed?.setConnectionState?.(text);
        if (isLive) {
          feed?.setConnectionNotice?.('');
        }
        if (text === 'retry…' || text === '连接失败') {
          this.sseWasRetry = true;
        } else if (isLive && (this.sseWasRetry || this.reconcileOnLive)) {
          const needReconcile = this.sseWasRetry || this.reconcileOnLive;
          this.sseWasRetry = false;
          this.reconcileOnLive = false;
          if (agentBar) {
            void this.refreshAgents(this.curThread, agentBar.lifecycleSeq || 0);
          }
          this.scheduleActivityRefreshSoon();
          if (needReconcile) {
            this.scheduleReconcile();
          }
        }
        if (this.deps.onConnState) {
          this.deps.onConnState(text);
        } else {
          byId(doc, IDS.connState).textContent = text;
          const mobile = byId(doc, 'mConnState');
          if (mobile) {
            mobile.textContent = text;
          }
        }
      },
      onError: (msg) => feed.setConnectionNotice?.(msg),
      onLoadingChange: (active) => feed.setHistoryLoading?.(active),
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
      isSameOpenSession({
        targetKey: tk,
        currentKey: prevTk,
        openedKey: this._openedTk || '',
        sessionKey: session?.threadKey || '',
        agentBarKey: agentBar ? agentBar.threadKey : tk,
      })
    ) {
      return Promise.resolve();
    }
    feed.setViewKey?.(viewScrollKey(tk, DEFAULT_FOCUS));
    this._openedTk = tk;
    this.reqGen += 1;
    this.curThread = tk;
    this.deps.onThreadChanged?.(tk);
    writeText(STORAGE_KEYS.lastThread, tk);
    model.select(tk);
    const targetHash = '#' + encodeURIComponent(tk);
    if (location.hash !== targetHash) {
      history.replaceState(null, '', targetHash);
    }
    this.deps.onThreadWillOpen?.(tk);
    const prevSnap = prevTk ? session?.cache?.getMemory(prevTk) : null;
    if (prevSnap && feed.domReady) {
      const meta = feed.captureSnapshotMeta?.() || {};
      if (prevSnap.data) {
        session.cache.put?.(prevTk, {
          ...prevSnap.data,
          scrollTop: feed.feedEl?.scrollTop || 0,
          heightByTaskId: { ...(prevSnap.data.heightByTaskId || {}), ...(meta.heightByTaskId || {}) },
          scrollAnchor: meta.scrollAnchor || prevSnap.data.scrollAnchor,
        }, prevSnap.etag || '');
      } else if (session.cache.putMemory) {
        session.cache.putMemory(prevTk, {
          ...prevSnap,
          scrollTop: feed.feedEl?.scrollTop || 0,
          heightByTaskId: { ...(prevSnap.heightByTaskId || {}), ...(meta.heightByTaskId || {}) },
          scrollAnchor: meta.scrollAnchor || prevSnap.scrollAnchor,
        });
      }
    }
    this.renderedEpoch = '';
    this.renderedThreadEpoch = '';
    this.reconcileSeq += 1;
    if (this.reconcileTimer !== null) {
      clearTimeout(this.reconcileTimer);
      this.reconcileTimer = null;
    }
    const memEntry = session?.cache?.getMemory(tk);
    const hasSnapshot = Boolean(memEntry?.threadEpoch || memEntry?.data?.thread_epoch);
    if (!hasSnapshot) {
      feed.reset();
    }
    if (agentBar) {
      agentBar.reset(tk);
    }
    this.deps.onThreadOpen?.(tk);
    this.syncTitlebar();
    composer.activateThread(tk);
    this.pruneAbandonedGroupThread(prevTk, tk);
    if (agentBar && tk) {
      void this.refreshAgents(tk, agentBar.lifecycleSeq || 0, this.reqGen);
    }
    return session.open(tk, this.sessionHandlers());
  }

  reloadCurrent() {
    const tk = this.curThread;
    if (!tk || !this.deps.session) {
      return Promise.resolve();
    }
    this.reqGen += 1;
    this.renderedEpoch = '';
    this.renderedThreadEpoch = '';
    return this.deps.session.open(tk, this.sessionHandlers());
  }

  newSession() {
    this.deps.palette.close();
    this.deps.setMobilePage('chat');
    this.navigate('web:' + String(Date.now()));
    this.deps.composer.focus();
  }
}
