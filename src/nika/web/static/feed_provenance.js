// Pure feed provenance classifier & internal protocol envelope stripper.
// Single-pass O(len) line scan; zero DOM / network dependencies.
// Provenance is decided from message metadata (sender / kind / origin_call_id)
// first; human speech is never scrubbed for receipt/intervention tokens.

export const FEED_LANE = Object.freeze({
  USER: 'user',
  STEER: 'steer',
  RECEIPT: 'receipt',
  PEER: 'peer',
});

const REPORT_STATUS_LABELS = Object.freeze({
  done: '已完成',
  need_decision: '待拍板',
  blocked: '受阻',
  handoff: '已转交',
  dispatched: '已入队',
  failed: '已中断',
});

const RE_RUNTIME = /^\[RuntimeContext:[^\n]*\]$/;
const RE_PEER_HEADER = /^\[异步回包\s*\|\s*peer_reply_([^\]\s]+)\]\s*$/;
const RE_PEER_WRAPPER = /^你之前通过 message_peer 发给\s+(\S+)\s+的异步/;
const RE_PEER_INTERRUPT = /中断（状态：([^）]+)）/;
const RE_REPORT_HEADER = /^\[([a-zA-Z0-9_-]+)\s+report:\s*(done|need_decision|blocked|handoff|dispatched)\]$/i;
const RE_RECEIPT = /^\[execution_receipt:\s*([^\]]*)\]\s*$/;
const RE_STEER_PREFIX = /^\[来自 牢大（本人插话[^\]]*）\]\s*$/;
const RE_DELIVERY_HINT = /^请验收后直接向牢大交付\/汇总，或推进下一棒。\s*$/;

function reportStatusLabel(status) {
  return REPORT_STATUS_LABELS[String(status || '').trim()] || '回执';
}

function parseReceiptMeta(raw) {
  const out = {};
  for (const part of String(raw || '').split('|')) {
    const idx = part.indexOf('=');
    if (idx <= 0) {
      continue;
    }
    const key = part.slice(0, idx).trim();
    const val = part.slice(idx + 1).trim();
    if (key === 'steps' || key === 'tool_errors') {
      out[key] = Number(val) || 0;
    } else if (key === 'tools' || key === 'tools_truncated' || key === 'wiki_rev') {
      out[key] = val;
    }
  }
  return out;
}

function formatReceiptMeta(meta) {
  if (!meta || typeof meta !== 'object') {
    return '';
  }
  const parts = [];
  if (meta.steps) {
    parts.push(`${meta.steps} steps`);
  }
  if (meta.tools) {
    parts.push(String(meta.tools));
  }
  return parts.join(' · ');
}

function isEnvelopeBlock(lines, start) {
  // A runtime envelope block ([MessageContext] / [QueueReminder]) is always
  // terminated by a blank line before the body and contains envelope fields.
  let end = start + 1;
  let sawField = false;
  while (end < lines.length && lines[end].trim() !== '') {
    const t = lines[end].trim();
    if (t.startsWith('from:') || t.startsWith('reply_to:') || t.startsWith('queue:') || /^\d+\.\s/.test(t)) {
      sawField = true;
    }
    end++;
  }
  return sawField && end < lines.length ? end : -1;
}

function emptyParse(cleanText) {
  return {
    cleanText,
    stripped: false,
    isPeerReply: false,
    wasSteer: false,
    envelopeFrom: '',
    peerReplyTaskId: '',
    senderSpecialist: '',
    reportStatus: '',
    receiptMeta: null,
    interventions: [],
  };
}

// Strip protocol envelopes according to the message's provenance channel.
// `channel` is 'user' | 'peer' | 'receipt' (decided from metadata first).
export function stripProtocolEnvelope(raw, { channel = 'user' } = {}) {
  const text = String(raw || '');
  if (!text || text.indexOf('[') < 0) {
    return emptyParse(text.trim());
  }
  const lines = text.split('\n');
  let i = 0;
  let stripped = false;
  let wasSteer = false;
  let envelopeFrom = '';
  let sawEnvelope = false;

  // 1. Leading runtime envelope headers (only at the head of the turn).
  while (i < lines.length) {
    const trimmed = lines[i].trim();
    if (RE_RUNTIME.test(trimmed)) {
      stripped = true;
      sawEnvelope = true;
      i++;
      continue;
    }
    if (trimmed === '[MessageContext]') {
      const end = isEnvelopeBlock(lines, i);
      if (end < 0) break;
      for (let k = i + 1; k < end; k++) {
        const sub = lines[k].trim();
        if (sub.startsWith('from:')) {
          envelopeFrom = sub.slice(5).trim();
        }
      }
      stripped = true;
      sawEnvelope = true;
      i = end + 1;
      continue;
    }
    if (trimmed === '[QueueReminder]' && (sawEnvelope || channel !== 'user' || i === 0)) {
      const end = isEnvelopeBlock(lines, i);
      if (end < 0) break;
      stripped = true;
      sawEnvelope = true;
      i = end + 1;
      continue;
    }
    if (RE_STEER_PREFIX.test(trimmed) && !wasSteer) {
      wasSteer = true;
      stripped = true;
      i++;
      continue;
    }
    break;
  }
  while (i < lines.length && !lines[i].trim()) {
    i++;
  }

  const isReceipt = channel === 'receipt' || RE_PEER_HEADER.test((lines[i] || '').trim());
  if (!isReceipt) {
    const body = lines.slice(i).join('\n').trim();
    return { ...emptyParse(body), stripped, wasSteer, envelopeFrom };
  }

  // 2. Async peer-reply receipt envelope (metadata or explicit machine header).
  let peerReplyTaskId = '';
  let senderSpecialist = '';
  let reportStatus = '';
  let receiptMeta = null;
  const interventions = [];
  const bodyLines = [];

  if (i < lines.length) {
    const headMatch = RE_PEER_HEADER.exec(lines[i].trim());
    if (headMatch) {
      peerReplyTaskId = headMatch[1] || '';
      stripped = true;
      i++;
    }
  }
  if (i < lines.length) {
    const wrap = RE_PEER_WRAPPER.exec(lines[i].trim());
    if (wrap) {
      senderSpecialist = wrap[1] || '';
      const intr = RE_PEER_INTERRUPT.exec(lines[i].trim());
      if (intr) {
        reportStatus = String(intr[1] || 'failed').trim();
        bodyLines.push(`子任务执行中断（${reportStatus}），未产出最终结果。`);
      }
      stripped = true;
      i++;
    }
  }
  while (i < lines.length && !lines[i].trim()) i++;
  if (i < lines.length) {
    const rep = RE_REPORT_HEADER.exec(lines[i].trim());
    if (rep) {
      senderSpecialist = rep[1] || senderSpecialist;
      reportStatus = rep[2] || reportStatus;
      stripped = true;
      i++;
    }
  }

  let end = lines.length;
  while (end > i && !lines[end - 1].trim()) end--;
  // Consume trailing machine footer lines (delivery hint / receipt / intervention)
  // strictly from the tail of a confirmed peer-reply message.
  let changed = true;
  while (changed && end > i) {
    changed = false;
    const last = lines[end - 1].trim();
    if (RE_DELIVERY_HINT.test(last)) {
      stripped = true;
      end--;
      changed = true;
      continue;
    }
    const rec = RE_RECEIPT.exec(last);
    if (rec) {
      receiptMeta = parseReceiptMeta(rec[1]);
      stripped = true;
      end--;
      changed = true;
      continue;
    }
    // [user_intervention: ...] may span multiple lines and ends with ']'.
    if (last.endsWith(']')) {
      let start = end - 1;
      while (start >= i && !lines[start].trim().startsWith('[user_intervention:')) {
        start--;
      }
      if (start >= i && start < lines.length) {
        interventions.unshift(lines.slice(start, end).join('\n'));
        stripped = true;
        end = start;
        changed = true;
        continue;
      }
    }
  }
  for (let k = i; k < end; k++) {
    const rec = RE_RECEIPT.exec(lines[k].trim());
    if (rec && !receiptMeta) {
      receiptMeta = parseReceiptMeta(rec[1]);
      stripped = true;
      continue;
    }
    bodyLines.push(lines[k]);
  }
  const cleanText = bodyLines.join('\n').trim();
  return {
    cleanText,
    stripped,
    isPeerReply: true,
    wasSteer,
    envelopeFrom,
    peerReplyTaskId,
    senderSpecialist,
    reportStatus,
    receiptMeta,
    interventions,
  };
}

export function classifyFeedProvenance(input = {}) {
  const raw = String(input.text ?? input.prompt ?? '');
  const sender = String(input.sender || input.sender_type || '').trim();
  const kind = String(input.kind || '').trim();
  const originCallId = String(input.originCallId || input.origin_call_id || '');
  const role = String(input.role || '').trim();
  const metaReceipt = sender === 'peer_reply' || originCallId.startsWith('peer_reply_');
  const metaPeer =
    Boolean(input.isAgent) ||
    sender === 'agent' ||
    sender === 'consult' ||
    sender === 'handoff' ||
    sender === 'wish' ||
    sender === 'dispatch' ||
    (kind && kind !== 'ingress' && sender !== 'user') ||
    (role === 'peer' && sender !== 'user');
  const channel = metaReceipt ? 'receipt' : metaPeer ? 'peer' : 'user';
  let stripped = stripProtocolEnvelope(raw, { channel });
  if (!metaReceipt && !metaPeer && stripped.envelopeFrom.includes('（分身协作')) {
    stripped = stripProtocolEnvelope(raw, { channel: 'peer' });
  }
  const isReceipt = metaReceipt || stripped.isPeerReply;
  const senderSpecialist =
    stripped.senderSpecialist ||
    String(input.senderSpecialist || input.sender_specialist || '').trim();
  if (isReceipt) {
    const reportStatus =
      stripped.reportStatus ||
      String(input.reportStatus || input.report_status || 'done').trim() ||
      'done';
    return {
      lane: FEED_LANE.RECEIPT,
      cleanText: stripped.cleanText,
      summary: stripped.cleanText || '（未附摘要）',
      isUserBubble: false,
      isReceiptCard: true,
      senderSpecialist: senderSpecialist || 'main',
      reportStatus,
      statusLabel: reportStatusLabel(reportStatus),
      receiptMeta: stripped.receiptMeta,
      receiptText: formatReceiptMeta(stripped.receiptMeta),
      interventions: stripped.interventions,
    };
  }
  const isPeerLane =
    metaPeer || (!sender || sender !== 'user') && stripped.envelopeFrom.includes('（分身协作');
  if (isPeerLane) {
    return {
      lane: FEED_LANE.PEER,
      cleanText: stripped.cleanText,
      isUserBubble: false,
      isReceiptCard: false,
      isSteer: false,
      senderSpecialist: senderSpecialist || String(input.sender_specialist || 'main'),
    };
  }
  if (input.isSteer || stripped.wasSteer) {
    return {
      lane: FEED_LANE.STEER,
      cleanText: stripped.cleanText,
      isUserBubble: true,
      isReceiptCard: false,
      isSteer: true,
      senderSpecialist: String(input.specialist || '').trim(),
    };
  }
  return {
    lane: FEED_LANE.USER,
    cleanText: stripped.cleanText,
    isUserBubble: true,
    isReceiptCard: false,
    isSteer: false,
    senderSpecialist: '',
  };
}

export function planDispatchCardLayout({ status = '', hasSummary = false } = {}) {
  const terminal =
    status === 'done' ||
    status === 'failed' ||
    status === 'stopped' ||
    status === 'handoff' ||
    status === 'interrupted';
  const showSummaryFirst = terminal && Boolean(hasSummary);
  return {
    cardOpen: !terminal || showSummaryFirst,
    goalOpen: !showSummaryFirst,
    summaryOpen: true,
  };
}
