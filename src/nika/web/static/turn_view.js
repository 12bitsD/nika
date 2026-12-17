import { copyText } from './controls.js';
import { DispatchCard } from './dispatch_card.js';
import { mountChatImages, renderUserMessageText } from './ref_render.js';
import { TurnSteps } from './steps.js';
import { MarkdownStreamView } from './stream_markdown.js';
import { shouldAutoCollapse } from './scroll_state.js';

const LONG_REPLY_CHARS = 1500;
const LONG_REPLY_BLOCKS = 16;
const INLINE_IMAGE_MIMES = new Set([
  'image/png', 'image/jpeg', 'image/gif', 'image/webp',
]);

export function normalizeTurnArtifact(item) {
  const raw = typeof item === 'string' ? { path: item } : item || {};
  const path = String(raw.path || '').trim();
  if (!path) {
    return null;
  }
  return { path, target: String(raw.target || '') };
}

function nodeContains(root, target) {
  let cur = target;
  while (cur) {
    if (cur === root) {
      return true;
    }
    cur = cur.parentNode;
  }
  return false;
}

export const USER_INPUT_SOURCE = Object.freeze({
  kind: 'ingress',
  sender: 'user',
  role: 'user',
  senderSpecialist: '',
});

const MACHINE_EVENT_PREFIXES = [
  'cron:',
  'watch:',
  'watch_notify:',
  'github:',
  'internal:',
];
const MACHINE_STEER_SOURCES = new Set(['cron', 'github', 'internal', 'watch']);

function hasMachineEventId(meta = {}) {
  const id = String(meta.origin_event_id || meta.origin_call_id || '')
    .trim()
    .toLowerCase();
  return MACHINE_EVENT_PREFIXES.some((prefix) => id.startsWith(prefix));
}

/**
 * Classify a turn from the backend's `sender` field plus machine ingress
 * prefixes (cron/watch/github wakes are stored as `sender: 'user'`).
 * Boundary: wire turn payloads do not expose speaker.is_owner, so non-owner
 * messages inside a Feishu group thread cannot be told apart from the owner's.
 */
export function resolveTurnSource(meta = {}) {
  const kind = String(meta.kind || '').trim();
  const rawSender = String(meta.sender || '').trim();
  const senderSpecialist = String(meta.sender_specialist || '').trim();
  const machine = hasMachineEventId(meta);
  if (machine) {
    return {
      kind,
      sender: rawSender || 'watch',
      role: 'peer',
      senderSpecialist,
    };
  }
  if (rawSender) {
    return {
      kind,
      sender: rawSender,
      role: rawSender === 'user' ? 'user' : 'peer',
      senderSpecialist,
    };
  }
  if (kind && kind !== 'ingress') {
    return { kind, sender: kind, role: 'peer', senderSpecialist };
  }
  return { kind, sender: rawSender, role: 'user', senderSpecialist };
}

export function resolveSteerSource(meta = {}) {
  const channel = String(meta.source || '').trim().toLowerCase();
  if (!MACHINE_STEER_SOURCES.has(channel) && !hasMachineEventId(meta)) {
    return USER_INPUT_SOURCE;
  }
  return {
    kind: 'steer',
    sender: channel || 'watch',
    role: 'peer',
    senderSpecialist: String(meta.sender_specialist || '').trim(),
  };
}

export class TurnView {
  constructor(doc, taskId, specialist) {
    this.doc = doc;
    this.key = taskId;
    this.spec = specialist || 'main';
    this.sessionId = '';
    this.approval = null;
    this._rawText = '';
    this._lastStep = 0;
    this._segments = [];
    this.createdAt = '';
    this.steerBalance = new Map();
    this.userInputs = [];
    this.source = resolveTurnSource();
    this.promptText = '';
    this.longExpanded = false;
    this.body = null;
    this.longToggle = null;
    this.md = null;
    this.head = null;
    this.steps = new TurnSteps(doc);
    this.firstSeq = Number.POSITIVE_INFINITY;
    this.lastSeq = 0;
    this.historyAppliedSeq = 0;
    this.appliedDeltaSeq = 0;
    this.appliedDeltaByStep = new Map();
    this.appliedDeltaSeqByStep = new Map();
    this.placed = false;
    this.promptRendered = false;
    // Prompt lines are per source task: a folded decision child shares this
    // view with its parent dispatch turn and still needs its own line.
    this.promptTaskKeys = new Set();
    this.terminal = false;
    this.finalized = false;
    this.settledAt = '';
    this.streaming = false;
    this.deferRender = false;
    this._pendingBodyRender = null;
    this.longMeasured = false;
    this._frameIntersecting = null;
    this.onFork = null;
    this.onRegenerate = null;
    this.onFetchPrompt = null;
    this.onFetchModels = null;
    this.actionsEl = null;
    this.modelMenuEl = null;
    this.regenBtn = null;
    this.modelBtn = null;
    this.regenPending = false;
    this.regenBlockedReason = '';
    this.promptTruncated = false;
    this._finalText = '';
    this._menuSeq = 0;
    this._menuDocClick = null;
    this._menuDocKey = null;
    this.isTopLevel = true;
    this.waitTimer = null;
    this.waitTick = null;
    this.onWaitingTick = null;
    this.connLive = true;
    this.attMap = new Map();
    this.userLines = [];
    this.chatImageOpts = null;

    this.root = doc.createElement('section');
    this.root.className = 'turn';
    this.root.dataset.taskId = taskId;
    this.slot = doc.createElement('div');
    this.slot.className = 'turn-slot';
    this.root.append(this.steps.box, this.slot);
    this.syncLiveFlag();
  }

  syncLiveFlag() {
    const live = !this.terminal || Boolean(this.approval);
    this.root?.classList?.toggle('is-live', live);
    const attr = this.streaming ? 'true' : 'false';
    if (this.root?.dataset && this.root.dataset.streaming !== attr) {
      this.root.dataset.streaming = attr;
    }
  }

  reopenForRun() {
    this.isBlocked = false;
    this.isHistorical = false;
    this.approval = null;
    this.terminal = false;
    this.finalized = false;
    this.settledAt = '';
    this.streaming = true;
    this.steps.settled = false;
    this.steps.awaitingResume = false;
    this.syncLiveFlag();
  }

  setSpecialist(specialist) {
    if (!specialist || this.spec === specialist) {
      return;
    }
    this.spec = specialist;
    const badge = this.head?.querySelector('.badge');
    if (badge) {
      badge.textContent = specialist;
    }
    this.dispatchCard?.update({ specialist });
  }

  renderArtifacts(artifacts, { onPreview, onPopout } = {}) {
    const list = (Array.isArray(artifacts) ? artifacts : [])
      .map(normalizeTurnArtifact)
      .filter(Boolean);
    if (!list.length || !this.slot) {
      return;
    }
    const doc = this.doc;
    const mount = () => {
      let card = this.artifactsEl;
      if (!card) {
        card = doc.createElement('div');
        card.className = 'turn-artifacts';
        this.artifactsEl = card;
        if (this.actionsEl?.parentNode === this.slot) {
          this.slot.insertBefore(card, this.actionsEl);
        } else {
          this.slot.appendChild(card);
        }
      }
      card.replaceChildren();
      const head = doc.createElement('div');
      head.className = 'turn-artifacts-head';
      head.textContent = '本轮产物 (' + String(list.length) + ')';
      card.appendChild(head);
      for (const { path: p, target } of list) {
        const opts = { target };
        const row = doc.createElement('div');
        row.className = 'turn-artifact-row';
        const open = doc.createElement('button');
        open.type = 'button';
        open.className = 'turn-artifact-open';
        open.setAttribute('data-artifact-path', p);
        if (target) {
          open.setAttribute('data-artifact-target', target);
        }
        open.title = '在预览面板打开 ' + p + (target ? '（本卡副本）' : '');
        open.textContent = p;
        open.onclick = () => onPreview?.(p, opts);
        const pop = doc.createElement('button');
        pop.type = 'button';
        pop.className = 'btn subtle sm turn-artifact-pop';
        pop.setAttribute('data-artifact-popout', p);
        pop.textContent = '新窗口打开';
        pop.onclick = () => onPopout?.(p, opts);
        row.append(open, pop);
        card.appendChild(row);
      }
    };
    if (this.onPreserveAnchor) {
      this.onPreserveAnchor(mount);
    } else {
      mount();
    }
  }

  setSourceMeta(meta = {}) {
    if (!meta) {
      return;
    }
    const next = resolveTurnSource(meta);
    if (next.kind || next.sender) {
      // Folding a user's [Decision ...] resume child into a peer dispatch turn
      // must not reclassify the parent dispatch as user-originated.
      const keepPeerRole =
        (this.source?.role === 'peer' || Boolean(this.dispatchCard))
        && next.role === 'user';
      this.source = {
        kind: next.kind || this.source.kind,
        sender: next.sender || this.source.sender,
        role: keepPeerRole ? 'peer' : next.role,
        senderSpecialist: next.senderSpecialist || this.source.senderSpecialist,
      };
    } else if (next.senderSpecialist && !this.source.senderSpecialist) {
      this.source = { ...this.source, senderSpecialist: next.senderSpecialist };
    }
    for (const input of this.userInputs) {
      if (!input.explicitSource && !input.source.kind && !input.source.sender) {
        input.source = { ...this.source };
      }
    }
  }

  updateDispatch(meta, hooks) {
    if (!this.dispatchCard) {
      this.dispatchCard = new DispatchCard(this.doc, hooks || {});
      this.root.insertBefore(this.dispatchCard.root, this.steps.box);
    }
    this.dispatchCard.update({ specialist: this.spec, ...meta });
  }

  syncDispatchProjection(agent = '') {
    const projected = Boolean(
      this.dispatchCard && agent && (this.spec || 'main') !== agent,
    );
    this.root.classList.toggle('is-dispatch-projection', projected);
    return projected;
  }

  setCreatedAt(ts) {
    if (!this.createdAt && ts) {
      this.createdAt = ts;
    }
  }

  ensureBody() {
    if (this.body) {
      return this.body;
    }
    this.head = this.doc.createElement('div');
    this.head.className = 'agent-head';
    const badge = this.doc.createElement('span');
    badge.className = 'badge';
    badge.textContent = this.spec;
    const time = this.doc.createElement('span');
    const parsed = this.createdAt ? new Date(this.createdAt) : null;
    const valid = parsed && !Number.isNaN(parsed.getTime());
    const when = valid ? parsed : new Date();
    time.textContent = when.toLocaleTimeString('zh-CN', {
      hour12: false,
    });
    this.head.append(badge, time);
    this.body = this.doc.createElement('div');
    this.body.className = 'agent-body';
    this.md = new MarkdownStreamView(this.doc, this.body, {
      onPreserveAnchor: (fn) => {
        if (this.onPreserveAnchor) {
          this.onPreserveAnchor(fn);
        } else {
          fn();
        }
      },
    });
    this.md.onBlockMounted = (el) => {
      if (this.chatImageOpts) {
        mountChatImages(el, this.doc, this.chatImageOpts());
      }
    };
    this.slot.insertBefore(this.head, this.slot.children[0] ?? null);
    this.slot.insertBefore(this.body, this.slot.children[1] ?? null);
    return this.body;
  }

  ensureLongToggle() {
    if (this.longToggle) {
      return this.longToggle;
    }
    const btn = this.doc.createElement('button');
    btn.type = 'button';
    btn.className = 'long-reply-toggle';
    btn.onclick = () => {
      const apply = () => {
        const wasCollapsed = Boolean(
          this.body?.classList.contains('is-collapsed'),
        );
        this.longExpanded = wasCollapsed;
        this.syncLongReply(this.composeText(), false, { manual: true });
      };
      if (this.onPreserveAnchor) {
        this.onPreserveAnchor(apply);
      } else {
        apply();
      }
    };
    const children = Array.from(this.slot.children);
    const idx = children.indexOf(this.body);
    this.slot.insertBefore(btn, children[idx + 1] ?? null);
    this.longToggle = btn;
    return btn;
  }

  needsLongLayout() {
    const blocks = this.md?.slots?.length || 0;
    return (
      this.composeText().length >= LONG_REPLY_CHARS ||
      blocks >= LONG_REPLY_BLOCKS
    );
  }

  measureStreaming(getFeedRect) {
    if (!this.needsLongLayout()) {
      this._frameIntersecting = Boolean(this.root?.isConnected);
      return;
    }
    let intersecting = Boolean(this.root?.isConnected);
    if (
      this.root?.isConnected &&
      !this.root.classList.contains('hidden') &&
      typeof this.root.getBoundingClientRect === 'function' &&
      typeof this.feedEl?.getBoundingClientRect === 'function'
    ) {
      const fr = getFeedRect();
      if (fr) {
        const r = this.root.getBoundingClientRect();
        intersecting = r.bottom > fr.top && r.top < fr.bottom;
      }
    }
    this._frameIntersecting = intersecting;
  }

  syncLongReply(
    text,
    streaming,
    { manual = false, selection = null, measured = false } = {},
  ) {
    if (!this.body) {
      return;
    }
    const blocks = this.md?.slots?.length || 0;
    const isLong =
      text.length >= LONG_REPLY_CHARS || blocks >= LONG_REPLY_BLOCKS;
    const sel = selection || this.doc.getSelection?.();
    const hasSelection = selection
      ? Boolean(
          !selection.collapsed &&
            (this.body.contains?.(selection.anchorNode) ||
              this.body.contains?.(selection.focusNode)),
        )
      : Boolean(sel && !sel.isCollapsed && this.body.contains?.(sel.anchorNode));
    let intersecting =
      measured && this._frameIntersecting !== null
        ? this._frameIntersecting
        : Boolean(this.root?.isConnected);
    if (
      !manual &&
      !measured &&
      !this._skipSyncMeasure &&
      isLong &&
      this.root?.isConnected &&
      !this.root.classList.contains('hidden') &&
      typeof this.root.getBoundingClientRect === 'function' &&
      typeof this.feedEl?.getBoundingClientRect === 'function'
    ) {
      const r = this.root.getBoundingClientRect();
      const fr = this.feedEl.getBoundingClientRect();
      intersecting = r.bottom > fr.top && r.top < fr.bottom;
    }
    const wasCollapsed = this.body.classList.contains('is-collapsed');
    const skippedOffscreen =
      !manual &&
      this.root?.isConnected &&
      typeof this.root.checkVisibility === 'function' &&
      this.root.checkVisibility({ contentVisibilityAuto: true }) === false;
    if (!skippedOffscreen && (isLong || wasCollapsed)) {
      this.longMeasured = true;
    }
    const collapsed = manual
      ? Boolean(isLong && !this.longExpanded)
      : Boolean(
          (wasCollapsed && !streaming && !this.longExpanded && !hasSelection) ||
            shouldAutoCollapse({
              isLong,
              streaming,
              expanded: this.longExpanded,
              intersecting,
              hasSelection,
            }),
        );
    const apply = () => {
      this.body.classList.toggle('is-collapsed', collapsed);
      if (!isLong && !this.longToggle) {
        return;
      }
      const btn = this.ensureLongToggle();
      btn.classList.toggle('hidden', !isLong);
      const label = collapsed
        ? '展开全文（约 ' + String(text.length) + ' 字）⌄'
        : '收起长回复 ⌃';
      if (btn.textContent !== label) {
        btn.textContent = label;
      }
      const expanded = String(!collapsed);
      if (btn.getAttribute('aria-expanded') !== expanded) {
        btn.setAttribute('aria-expanded', expanded);
      }
    };
    if (collapsed !== wasCollapsed && this.onPreserveAnchor && this.root?.isConnected) {
      this.onPreserveAnchor(apply);
    } else {
      apply();
    }
  }

  agentMarkdown() {
    return this._finalText || this._rawText || this.composeText();
  }

  composeText() {
    const prior = this._segments.join('\n\n---\n\n');
    if (!prior) {
      return this._rawText;
    }
    return this._rawText ? `${prior}\n\n---\n\n${this._rawText}` : prior;
  }

  renderBody(opts = {}) {
    if (this.deferRender) {
      this._pendingBodyRender = opts;
      return;
    }
    this._pendingBodyRender = null;
    const { streaming = false, selection = null, measured = false } = opts;
    this.ensureBody();
    if (this.streaming !== streaming) {
      this.streaming = streaming;
      this.syncLiveFlag();
    }
    const text = this.composeText();
    const sel =
      selection ||
      (this.md?.snapshotInteraction
        ? this.md.snapshotInteraction()
        : this.doc.getSelection?.());
    if (streaming) {
      this.md.update(text, true, { selection: sel });
    } else {
      this.md.finish(text, { selection: sel });
    }
    this.syncLongReply(text, streaming, { selection: sel, measured });
  }

  ingestDelta(delta, step = 0) {
    if (this.finalized) {
      return 'ignore';
    }
    const chunk = String(delta || '');
    const crossedStep =
      step > 0 &&
      this._lastStep > 0 &&
      step !== this._lastStep &&
      Boolean(this._rawText.trim());
    if (chunk && crossedStep) {
      this._rawText = this._rawText.replace(/\n+$/, '') + '\n\n';
    }
    if (step > 0) {
      this._lastStep = step;
    }
    this._rawText += chunk;
    if (this.terminal) {
      this.finalizeStreaming();
      return 'final';
    }
    if (!this.streaming) {
      this.streaming = true;
      this.syncLiveFlag();
    }
    return 'stream';
  }

  alignReplayDelta(delta, step = 0, attempt = 0, taskId = this.key, firstSeq = 0) {
    const chunk = String(delta || '');
    if (!chunk) return chunk;
    // Align compacted /history deltas against what is already on screen.
    // Per-(task, step, attempt) compactions (carrying first_seq) only ever
    // contain one step's text, so a new step that happens to start with the
    // previous step's text ("OK" -> "OK, next") must never be prefix-stripped.
    // Whole-task multi-step compactions (no first_seq, containing '\n\n') may
    // span steps or approval-sealed segments.
    const raw = this._rawText || '';
    const full = this.composeText();
    const tid = String(taskId || this.key);
    const curAttempt =
      Number(attempt) || this.steps?.attemptByStep?.get(step) || 1;
    const stepPrefix =
      this.appliedDeltaByStep?.get(this.deltaAttemptKey(step, attempt, tid)) || '';
    let sawOwnAttempt = Boolean(stepPrefix);
    let sawOtherAttempt = false;
    for (const k of this.appliedDeltaByStep?.keys?.() || []) {
      const parts = k.split(':');
      if (parts.length === 3 && parts[0] === tid && Number(parts[2]) === step) {
        if (Number(parts[1]) === curAttempt) sawOwnAttempt = true;
        else sawOtherAttempt = true;
      }
    }
    if (sawOtherAttempt && !sawOwnAttempt) {
      // First compacted chunk of a retry attempt for this step: _rawText still
      // holds the previous attempt's text and must not swallow the new attempt.
      return chunk;
    }
    const sameStep = !step || step === this._lastStep;
    const currentStepText =
      sameStep && raw.includes('\n\n')
        ? raw.slice(raw.lastIndexOf('\n\n') + 2)
        : '';
    let candidates;
    let crossStepWholeTurn = false;
    let wholeTurnCandidates = [];
    if (Number(firstSeq) > 0 && chunk.includes('\n\n')) {
      // Multi-step merged block (e.g. uninterrupted terminal turn compacted
      // across steps that each restart attempt=1): allow whole-turn prefix
      // matches when the chunk genuinely spans beyond the rendered prefix.
      candidates = sameStep ? [stepPrefix, currentStepText] : [stepPrefix];
      wholeTurnCandidates = [raw, full];
    } else if (Number(firstSeq) > 0) {
      candidates = sameStep ? [stepPrefix, currentStepText] : [stepPrefix];
    } else if (sameStep) {
      const singleStepRaw = raw.includes('\n\n') ? '' : raw;
      const sealedFull = this._segments.length ? full : '';
      candidates = [stepPrefix, currentStepText, singleStepRaw, sealedFull];
    } else if (chunk.includes('\n\n')) {
      candidates = [raw, full];
      crossStepWholeTurn = true;
    } else {
      candidates = [stepPrefix];
    }
    for (const rendered of candidates) {
      if (!rendered) continue;
      if (!crossStepWholeTurn && (rendered === chunk || rendered.startsWith(chunk))) {
        if (step > 0) this._lastStep = step;
        return '';
      }
      if (
        chunk.startsWith(rendered)
        && (!crossStepWholeTurn || chunk.length > rendered.length)
      ) {
        if (step > 0) this._lastStep = step;
        return chunk.slice(rendered.length);
      }
    }
    for (const rendered of wholeTurnCandidates) {
      if (rendered && chunk.startsWith(rendered) && chunk.length > rendered.length) {
        if (step > 0) this._lastStep = step;
        return chunk.slice(rendered.length);
      }
    }
    return chunk;
  }

  deltaAttemptKey(step, attempt = 0, taskId = this.key) {
    const att =
      Number(attempt) || this.steps?.attemptByStep?.get(step) || 1;
    return `${taskId || this.key}:${att}:${step}`;
  }

  resetDeltaPrefixesForTask(taskId) {
    if (!this.appliedDeltaByStep || !taskId) {
      return;
    }
    const prefix = `${taskId}:`;
    for (const k of [...this.appliedDeltaByStep.keys()]) {
      if (!k.startsWith(prefix)) {
        this.appliedDeltaByStep.delete(k);
      }
    }
    for (const k of [...(this.appliedDeltaSeqByStep?.keys() || [])]) {
      if (!k.startsWith(prefix)) {
        this.appliedDeltaSeqByStep.delete(k);
      }
    }
  }

  settle({
    text = '', label = 'done', terminal = false, finalized = false,
    telemetry = '',
  } = {}) {
    this.stopWaiting();
    this.terminal = this.terminal || terminal;
    if (this.terminal || label === 'waiting') {
      // Terminal or approval-sealed segments no longer receive live deltas for
      // this task; a resumed turn runs under a new task_id and step numbering.
      this.appliedDeltaByStep?.clear();
      this.appliedDeltaSeqByStep?.clear();
    }
    this.finalized = this.finalized || finalized;
    this.streaming = false;
    this.syncLiveFlag();
    if (finalized && text) {
      this._finalText = String(text);
    }
    if (label === 'waiting') {
      this.sealSegment(text);
    } else if (text) {
      this.setBodyText(text);
    } else {
      this.finalizeStreaming();
    }
    this.steps.settle(label);
    if (terminal) {
      this.markSettled();
    }
    if (telemetry) {
      if (!this.telemetryEl) {
        this.telemetryEl = this.doc.createElement('div');
        this.telemetryEl.className = 'turn-telemetry';
        this.slot.appendChild(this.telemetryEl);
      }
      this.telemetryEl.textContent = telemetry;
    }
  }

  markSettled() {
    const sysTurn = this.key === '__sys__';
    if (
      this.actionsEl ||
      !this.isTopLevel ||
      sysTurn ||
      (!this.onFork && !this.onRegenerate)
    ) {
      return;
    }
    const bar = this.doc.createElement('div');
    bar.className = 'turn-actions';

    const copyBtn = this.doc.createElement('button');
    copyBtn.type = 'button';
    copyBtn.className = 'turn-copy-btn';
    copyBtn.textContent = '复制';
    copyBtn.title = '复制原始 Markdown 回复';
    copyBtn.setAttribute('aria-label', '复制回复 Markdown');
    copyBtn.onclick = (e) => {
      e?.stopPropagation?.();
      const hit = e?.target?.closest?.('.turn-copy-btn') || copyBtn;
      void copyText(this.doc, this.agentMarkdown(), hit);
    };
    bar.appendChild(copyBtn);

    if (this.onRegenerate) {
      const regenBtn = this.doc.createElement('button');
      regenBtn.type = 'button';
      regenBtn.className = 'turn-regen-btn';
      regenBtn.textContent = '重新生成';
      regenBtn.title = '排除该轮后分叉并重新生成';
      regenBtn.setAttribute('aria-label', '重新生成该轮');
      regenBtn.onclick = (e) => {
        e?.stopPropagation?.();
        const hit = e?.target?.closest?.('.turn-regen-btn') || regenBtn;
        if (hit.disabled || this.regenPending) {
          return;
        }
        this.triggerRegenerate('');
      };
      bar.appendChild(regenBtn);
      this.regenBtn = regenBtn;

      const modelBtn = this.doc.createElement('button');
      modelBtn.type = 'button';
      modelBtn.className = 'turn-model-btn';
      modelBtn.textContent = '换模型重跑 ▾';
      modelBtn.title = '选择模型重新生成该轮';
      modelBtn.setAttribute('aria-label', '换模型重新生成');
      modelBtn.setAttribute('aria-haspopup', 'menu');
      modelBtn.setAttribute('aria-expanded', 'false');
      modelBtn.onclick = (e) => {
        e?.stopPropagation?.();
        const hit = e?.target?.closest?.('.turn-model-btn') || modelBtn;
        if (hit.disabled || this.regenPending) {
          return;
        }
        this.toggleModelMenu(hit);
      };
      bar.appendChild(modelBtn);
      this.modelBtn = modelBtn;
    }

    if (this.onFork) {
      const btn = this.doc.createElement('button');
      btn.type = 'button';
      btn.className = 'turn-fork-btn';
      btn.textContent = '分叉';
      btn.title = '从此轮分叉为新会话';
      btn.setAttribute('aria-label', '从此轮分叉');
      btn.onclick = (e) => {
        e?.stopPropagation?.();
        void this.onFork?.(this.key);
      };
      bar.appendChild(btn);
    }

    this.root.appendChild(bar);
    this.actionsEl = bar;
    this.syncRegenBusy();
  }

  setRegenBlocked(reason = '') {
    const next = String(reason || '');
    if (this.regenBlockedReason === next) {
      return;
    }
    this.regenBlockedReason = next;
    if (next) {
      this.closeModelMenu();
    }
    this.syncRegenBusy();
  }

  syncRegenBusy() {
    const disabled = Boolean(this.regenPending || this.regenBlockedReason);
    const buttons = [
      [this.regenBtn, '排除该轮后分叉并重新生成'],
      [this.modelBtn, '选择模型重新生成该轮'],
    ];
    for (const [btn, defaultTitle] of buttons) {
      if (btn) {
        btn.disabled = disabled;
        btn.setAttribute('aria-busy', String(this.regenPending));
        btn.title = this.regenPending
          ? '正在重新生成…'
          : this.regenBlockedReason || defaultTitle;
      }
    }
  }

  triggerRegenerate(model = '') {
    if (
      this.regenPending ||
      this.regenBlockedReason ||
      !this.onRegenerate
    ) {
      return;
    }
    this.regenPending = true;
    this.syncRegenBusy();
    this.closeModelMenu();
    Promise.resolve(this.onRegenerate(this.key, model))
      .catch(() => {})
      .finally(() => {
        this.regenPending = false;
        this.syncRegenBusy();
      });
  }

  toggleModelMenu(anchor) {
    if (this.modelMenuEl) {
      this.closeModelMenu();
      return;
    }
    const seq = ++this._menuSeq;
    const menu = this.doc.createElement('div');
    menu.className = 'turn-model-menu';
    menu.setAttribute('role', 'menu');
    const loading = this.doc.createElement('div');
    loading.className = 'turn-model-empty';
    loading.textContent = '加载可用模型…';
    menu.appendChild(loading);
    this.root?.classList?.add('has-menu');
    this.actionsEl?.appendChild(menu);
    this.modelMenuEl = menu;
    anchor?.setAttribute('aria-expanded', 'true');

    this._menuDocClick = (e) => {
      const target = e?.target;
      if (
        nodeContains(menu, target) ||
        (this.modelBtn && nodeContains(this.modelBtn, target))
      ) {
        return;
      }
      this.closeModelMenu();
    };
    this._menuDocKey = (e) => {
      if (e?.key === 'Escape') {
        this.closeModelMenu();
      }
    };
    this.doc.addEventListener?.('click', this._menuDocClick);
    this.doc.addEventListener?.('keydown', this._menuDocKey);

    Promise.resolve(this.onFetchModels ? this.onFetchModels(this.spec) : [])
      .then((list) => {
        if (seq !== this._menuSeq || this.modelMenuEl !== menu) {
          return;
        }
        if (loading.parentNode) {
          loading.parentNode.removeChild(loading);
        }
        const items = Array.isArray(list) ? list : [];
        if (!items.length) {
          const empty = this.doc.createElement('div');
          empty.className = 'turn-model-empty';
          empty.textContent = '暂无可用模型';
          menu.appendChild(empty);
          return;
        }
        for (const entry of items) {
          const alias = String(entry?.alias || '').trim();
          if (!alias) {
            continue;
          }
          const modelId = String(entry?.model_id || '').trim();
          const item = this.doc.createElement('button');
          item.type = 'button';
          item.className = 'turn-model-item';
          item.dataset.model = alias;
          item.setAttribute('role', 'menuitem');
          item.textContent =
            modelId && modelId !== alias ? `${alias} · ${modelId}` : alias;
          item.onclick = (e) => {
            e?.stopPropagation?.();
            const hit = e?.target?.closest?.('.turn-model-item') || item;
            this.triggerRegenerate(hit?.dataset?.model || alias);
          };
          menu.appendChild(item);
        }
      })
      .catch(() => {
        if (seq !== this._menuSeq || this.modelMenuEl !== menu) {
          return;
        }
        loading.textContent = '模型列表加载失败';
      });
  }

  closeModelMenu() {
    this._menuSeq += 1;
    if (this._menuDocClick) {
      this.doc.removeEventListener?.('click', this._menuDocClick);
      this._menuDocClick = null;
    }
    if (this._menuDocKey) {
      this.doc.removeEventListener?.('keydown', this._menuDocKey);
      this._menuDocKey = null;
    }
    if (this.modelMenuEl) {
      if (this.modelMenuEl.parentNode) {
        this.modelMenuEl.parentNode.removeChild(this.modelMenuEl);
      }
      this.modelMenuEl = null;
    }
    this.root?.classList?.remove('has-menu');
    this.modelBtn?.setAttribute('aria-expanded', 'false');
  }

  async copyUserPrompt(entry, btn) {
    let text = entry.text;
    if (this.promptTruncated && this.onFetchPrompt) {
      try {
        const full = await this.onFetchPrompt(this.key);
        if (typeof full === 'string' && full) {
          text = full;
        }
      } catch {
        // Fall back to the rendered preview when the detail request fails.
      }
    }
    await copyText(this.doc, text, btn);
  }

  sealSegment(text) {
    const segment = text || this._rawText;
    if (segment) {
      this._segments.push(segment);
    }
    this._rawText = '';
    this.steps.seal();
    this.finalizeStreaming();
  }

  appendError(
    text,
    { retryable = false, retryLabel = '重试', onRetry = null } = {},
  ) {
    const box = this.doc.createElement('div');
    box.className = 'err-box';
    box.textContent = '✗ ' + text;
    if (retryable && onRetry) {
      const btn = this.doc.createElement('button');
      btn.type = 'button';
      btn.className = 'btn sm err-retry';
      btn.textContent = retryLabel;
      btn.onclick = () => {
        btn.disabled = true;
        onRetry();
      };
      box.appendChild(btn);
    }
    this.slot.appendChild(box);
  }

  flushStreaming({ selection = null, measured = false } = {}) {
    try {
      this.renderBody({ streaming: true, selection, measured });
    } finally {
      this._frameIntersecting = null;
    }
  }

  flushDeferredBody() {
    if (!this.deferRender && !this._pendingBodyRender) {
      return;
    }
    const opts = this._pendingBodyRender || {};
    this.deferRender = false;
    this._pendingBodyRender = null;
    this.renderBody(opts);
  }

  resetForReplay() {
    this.stopWaiting();
    this._rawText = '';
    this._finalText = '';
    this._segments = [];
    this._lastStep = 0;
    // The body is rebuilt from scratch: keeping the applied-delta map would
    // make alignReplayDelta() treat the replayed text as already rendered and
    // return '' for it, leaving the replayed body empty.
    this.appliedDeltaByStep?.clear();
    this.appliedDeltaSeqByStep?.clear();
    this.appliedDeltaSeq = 0;
    this._pendingBodyRender = null;
    this.deferRender = false;
    this.terminal = false;
    this.finalized = false;
    this.streaming = false;
    this.isBlocked = false;
    this._longCollapsed = null;
    if (this.body) {
      this.body.remove();
      this.body = null;
    }
    if (this.longToggle) {
      this.longToggle.remove();
      this.longToggle = null;
    }
    // Release the stream view before dropping the reference: a replayed turn
    // otherwise leaks one subscribed markdown view per reset.
    this.md?.dispose?.();
    this.md = null;
    this.head = null;
    if (this.slot?.querySelectorAll) {
      for (const el of [...this.slot.querySelectorAll('.err-box, .agent-body, .long-reply-toggle')]) {
        el.remove();
      }
    }
    if (this.steps) {
      const prevSteps = this.steps;
      const anchorHook = prevSteps.onPreserveAnchor;
      prevSteps.box?.remove();
      this.steps = new TurnSteps(this.doc);
      this.steps.onPreserveAnchor = anchorHook;
      if (this.slot) {
        const first = this.slot.firstChild;
        if (first) this.slot.insertBefore(this.steps.box, first);
        else this.slot.appendChild(this.steps.box);
      }
    }
    this.syncLiveFlag();
  }

  finalizeStreaming() {
    if (!this.composeText() && !this.body) {
      return;
    }
    this.renderBody();
  }

  setBodyText(text) {
    this._rawText = text;
    this.renderBody();
  }

  claimSteerLine(text, isEcho) {
    const count = this.steerBalance.get(text) || 0;
    const matched = isEcho ? count > 0 : count < 0;
    const next = count + (isEcho ? -1 : 1);
    if (next === 0) {
      this.steerBalance.delete(text);
    } else {
      this.steerBalance.set(text, next);
    }
    return !matched;
  }

  claimPromptSlot(taskId) {
    const key = String(taskId || this.key || '');
    if (this.promptTaskKeys.has(key)) {
      return false;
    }
    this.promptTaskKeys.add(key);
    this.promptRendered = true;
    return true;
  }

  addPeerReceipt(prov, opts = {}) {
    if (!this.claimPromptSlot(opts.taskId)) {
      return false;
    }
    const card = this.doc.createElement('div');
    card.className = 'peer-receipt-card';
    card.dataset.status = prov.reportStatus || 'done';
    card.dataset.sender = prov.senderSpecialist || 'main';

    const head = this.doc.createElement('div');
    head.className = 'peer-receipt-head';
    const who = this.doc.createElement('span');
    who.className = 'peer-receipt-agent';
    who.textContent = `[${prov.senderSpecialist || 'main'}] 回执`;
    const status = this.doc.createElement('span');
    status.className = 'peer-receipt-status';
    status.textContent = prov.statusLabel || '已完成';
    head.append(who, status);
    if (prov.receiptText) {
      const meta = this.doc.createElement('span');
      meta.className = 'peer-receipt-meta';
      meta.textContent = prov.receiptText;
      head.appendChild(meta);
    }
    if (prov.interventions && prov.interventions.length > 0) {
      const intr = this.doc.createElement('span');
      intr.className = 'peer-receipt-intervention';
      intr.textContent = '含本人插话';
      intr.title = prov.interventions.join('\n');
      head.appendChild(intr);
    }
    card.appendChild(head);

    const summary = String(prov.summary || '');
    const body = this.doc.createElement('div');
    body.className = 'peer-receipt-summary';
    body.textContent = summary;
    card.appendChild(body);

    if (summary.length > 160) {
      body.classList.add('is-collapsed');
      const toggle = this.doc.createElement('button');
      toggle.type = 'button';
      toggle.className = 'peer-receipt-toggle';
      toggle.textContent = '展开全文';
      toggle.setAttribute('aria-expanded', 'false');
      toggle.onclick = (e) => {
        e?.stopPropagation?.();
        const collapsed = body.classList.toggle('is-collapsed');
        toggle.textContent = collapsed ? '展开全文' : '收起';
        toggle.setAttribute('aria-expanded', String(!collapsed));
      };
      card.appendChild(toggle);
    }

    this.root.insertBefore(card, this.steps.box);
    this.userInputs.push({
      el: card,
      text: summary,
      isSteer: false,
      taskId: String(opts.taskId || ''),
      copyBtn: null,
      source: opts.source ? { ...opts.source } : { ...this.source },
      explicitSource: Boolean(opts.source),
    });
    if (this.terminal) {
      this.markSettled();
    }
    return true;
  }

  addPeerLine(text, opts = {}) {
    if (!this.claimPromptSlot(opts.taskId)) {
      return false;
    }
    const el = this.doc.createElement('div');
    el.className = 'peer-input-line';
    el.dataset.sender = String(opts.source?.senderSpecialist || opts.source?.sender || 'main');
    if (opts.taskId) {
      el.dataset.taskId = String(opts.taskId);
    }
    const sign = this.doc.createElement('span');
    sign.className = 'prompt-sign prompt-sign-origin';
    sign.textContent = String(opts.origin || '来自分身');
    sign.title = sign.textContent;
    const content = this.doc.createElement('span');
    content.className = 'peer-input-line-text';
    content.textContent = text;
    el.append(sign, content);
    this.root.insertBefore(el, this.steps.box);
    if (this.terminal) {
      this.markSettled();
    }
    return true;
  }

  addUserLine(text, opts = {}) {
    const {
      isSteer = false, isEcho = false, skipBalance = false, origin = '',
    } = opts;
    if (!isSteer) {
      if (!this.claimPromptSlot(opts.taskId)) {
        return false;
      }
    } else if (!skipBalance && !this.claimSteerLine(text, isEcho)) {
      return false;
    }
    const el = this.doc.createElement('div');
    el.className = 'user-line';
    const sign = this.doc.createElement('span');
    const cleanOrigin = String(origin || '').trim();
    const hasOrigin = !isSteer && Boolean(cleanOrigin);
    sign.className = hasOrigin
      ? 'prompt-sign prompt-sign-origin'
      : 'prompt-sign';
    sign.textContent = isSteer ? '↳' : cleanOrigin || '你';
    if (hasOrigin) {
      sign.title = cleanOrigin;
    }
    const content = this.doc.createElement('span');
    content.className = 'user-line-text';
    renderUserMessageText(content, text, this.doc, {
      onSelectThread: (tk) => this.onSelectThread?.(tk),
    });
    el.append(sign, content);
    const entry = {
      el,
      text: String(text || ''),
      isSteer,
      taskId: isSteer ? '' : String(opts.taskId || ''),
      copyBtn: null,
      source: opts.source ? { ...opts.source } : { ...this.source },
      explicitSource: Boolean(opts.source),
    };
    this.userLines.push({ el, raw: entry.text, copyBtn: null });
    el.addEventListener?.('copy', (ev) => {
      const sel = this.doc.getSelection?.();
      if (sel && sel.isCollapsed) {
        return;
      }
      if (
        sel &&
        ((sel.anchorNode && !nodeContains(el, sel.anchorNode)) ||
          (sel.focusNode && !nodeContains(el, sel.focusNode)))
      ) {
        return;
      }
      if (ev?.clipboardData?.setData) {
        ev.preventDefault?.();
        ev.clipboardData.setData('text/plain', entry.text);
      }
    });
    if (!isSteer && this.isTopLevel) {
      const copyBtn = this.doc.createElement('button');
      copyBtn.type = 'button';
      copyBtn.className = 'turn-copy-user-btn';
      copyBtn.textContent = '复制';
      copyBtn.title = '复制原文';
      copyBtn.setAttribute('aria-label', '复制用户消息原文');
      copyBtn.onclick = (e) => {
        e?.stopPropagation?.();
        const hit = e?.target?.closest?.('.turn-copy-user-btn') || copyBtn;
        void this.copyUserPrompt(entry, hit);
      };
      el.appendChild(copyBtn);
      entry.copyBtn = copyBtn;
      this.userLines[this.userLines.length - 1].copyBtn = copyBtn;
    }
    this.root.insertBefore(el, this.steps.box);
    this.userInputs.push(entry);
    if (this.terminal) {
      this.markSettled();
    }
    return true;
  }

  recordStep(payload, { live = true } = {}) {
    if (this.terminal) {
      return false;
    }
    const changed = this.steps.record(payload, { live });
    if (live) {
      if (this.steps.waitingStep()) {
        this.startWaiting();
      } else {
        this.stopWaiting();
      }
    }
    return changed;
  }

  recordTtft(stepNum, ms, attempt = 0) {
    const sn = stepNum || this.steps.lastNum;
    if (!sn) {
      return;
    }
    this.steps.recordTtft(sn, ms, attempt);
    if (!this.steps.waitingStep()) {
      this.stopWaiting();
    }
  }

  recordTurnTtft(ms) {
    if (!Number.isFinite(ms) || ms < 0 || this.steps.firstTtft() != null) {
      return;
    }
    if (!this.steps.byNum.size) {
      this.steps.record({ step: 1, status: 'done' }, { live: false });
      this.steps.box.classList.remove('hidden');
    }
    const first = this.steps.byNum.keys().next().value;
    if (first) {
      this.steps.recordTtft(first, ms);
    }
  }

  setConnectionLive(live) {
    const next = Boolean(live);
    if (this.connLive === next) {
      return;
    }
    this.connLive = next;
    this.steps.setSyncPending(!next);
    if (!next) {
      this.stopWaiting();
    } else if (!this.terminal && this.steps.waitingStep()) {
      this.startWaiting();
    }
  }

  startWaiting() {
    if (
      this.waitTimer !== null ||
      this.terminal ||
      !this.connLive ||
      !this.steps.waitingStep() ||
      this.doc.visibilityState === 'hidden'
    ) {
      return;
    }
    const tick = () => {
      const sn = this.steps.waitingStep();
      if (!sn || this.terminal || !this.connLive) {
        this.stopWaiting();
        return;
      }
      const info = this.steps.byNum.get(sn);
      const now = globalThis.performance?.now?.() ?? Date.now();
      const elapsed = Math.max(0, (now - info.waitingSince) / 1000);
      this.steps.renderWaiting(elapsed);
      this.onWaitingTick?.(elapsed);
    };
    this.waitTick = tick;
    this.waitTimer = setInterval(tick, 100);
    this.waitTimer?.unref?.();
  }

  stopWaiting() {
    this.waitTick = null;
    if (this.waitTimer !== null) {
      clearInterval(this.waitTimer);
      this.waitTimer = null;
    }
  }

  dispose() {
    this.stopWaiting();
    this.closeModelMenu();
    this.md?.dispose();
    this.dispatchCard?.dispose();
  }

  attach(payload) {
    const url = String(payload?.url || '').trim();
    if (!url || !this.slot) {
      return false;
    }
    const key = String(payload.attachment_id || payload.id || url);
    if (this.attMap.has(key)) {
      return false;
    }
    const mime = String(payload.mime_type || '').toLowerCase().trim();
    const filename = String(payload.filename || '附件');
    const wrap = this.doc.createElement('div');
    wrap.className = 'att-out';
    wrap.dataset.attachmentId = key;
    if (INLINE_IMAGE_MIMES.has(mime)) {
      const img = this.doc.createElement('img');
      const w = Number(payload.width) || 0;
      const h = Number(payload.height) || 0;
      let prevH = 0;
      if (w > 0 && h > 0) {
        img.width = w;
        img.height = h;
        img.style.aspectRatio = `${w} / ${h}`;
      } else {
        img.style.aspectRatio = '16 / 10';
      }
      img.setAttribute('loading', 'lazy');
      img.decoding = 'async';
      img.dataset.scrollHandled = '1';
      img.dataset.lazySrc = url;
      img.alt = filename;
      img.addEventListener('load', () => {
        if (!w || !h) {
          img.style.aspectRatio = '';
        }
        this.onMediaLoad?.(img, prevH);
      });
      img.addEventListener('error', () => {
        img.classList.add('hidden');
        if (!wrap.querySelector?.('.chat-img-error')) {
          const note = this.doc.createElement('span');
          note.className = 'chat-img-note chat-img-error';
          note.setAttribute('role', 'note');
          note.textContent = '图片无法加载：' + filename;
          wrap.appendChild(note);
        }
      }, { once: true });
      img.setAttribute('referrerpolicy', 'no-referrer');
      img.setAttribute('tabindex', '0');
      img.setAttribute('role', 'button');
      img.title = '点击放大预览';
      const open = () => this.onOpenAttachment?.({
        url,
        name: filename || 'image.png',
        mime: mime || 'image/png',
      });
      img.addEventListener('click', open);
      img.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter' || ev.key === ' ') {
          ev.preventDefault();
          open();
        }
      });
      wrap.appendChild(img);
      if (this.onObserveImage) {
        this.onObserveImage(img);
      } else {
        img.src = url;
      }
      if (img.isConnected && typeof img.getBoundingClientRect === 'function') {
        prevH = img.getBoundingClientRect().height;
      }
    } else {
      const a = this.doc.createElement('a');
      a.href = url;
      a.target = '_blank';
      a.rel = 'noopener';
      a.textContent = filename;
      wrap.appendChild(a);
    }
    this.attMap.set(key, wrap);
    this.slot.appendChild(wrap);
    return true;
  }
}
