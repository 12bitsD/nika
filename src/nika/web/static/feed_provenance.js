// Pure feed provenance classifier & internal protocol envelope stripper.
// Single-pass O(len) line scan; zero DOM / network dependencies.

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
const RE_PEER_HEADER = /^\[异步回包\s*\|\s*peer_reply_([^\]\s]+)\]/;
const RE_PEER_WRAPPER = /^你之前通过 message_peer 发给\s+(\S+)\s+的异步/;
const RE_PEER_INTERRUPT = /中断（状态：([^）]+)）/;
const RE_REPORT_HEADER = /^\[([a-zA-Z0-9_-]+)\s+report:\s*(done|need_decision|blocked|handoff|dispatched)\]$/i;
const RE_RECEIPT = /^\[execution_receipt:\s*([^\]]*)\]$/;
const RE_STEER_PREFIX = /^\[来自 牢大[^\]]*\]\s*$/;
const RE_MSG_CTX_LINE = /^(from:|reply_to:|queue:|- #\d+\s)/;
const RE_QUEUE_ITEM = /^\d+\.\s/;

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

// Strip [RuntimeContext], [MessageContext], [QueueReminder], [execution_receipt],
// [异步回包 | peer_reply_*] protocol envelopes while preserving human words.
export function stripProtocolEnvelope(raw) {
  const text = String(raw || '');
  if (!text || text.indexOf('[') < 0) {
    return {
      cleanText: text.trim(),
      stripped: false,
      isPeerReply: false,
      wasSteer: false,
      peerReplyTaskId: '',
      senderSpecialist: '',
      reportStatus: '',
      receiptMeta: null,
      interventions: [],
    };
  }
  const lines = text.split('\n');
  const kept = [];
  const interventions = [];
  let i = 0;
  let stripped = false;
  let isPeerReply = false;
  let wasSteer = false;
  let peerReplyTaskId = '';
  let senderSpecialist = '';
  let reportStatus = '';
  let receiptMeta = null;
  let skipDeliveryHint = false;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();
    if (RE_RUNTIME.test(trimmed)) {
      stripped = true;
      i++;
      continue;
    }
    if (trimmed === '[MessageContext]') {
      stripped = true;
      i++;
      while (i < lines.length) {
        const sub = lines[i].trim();
        if (!sub) {
          i++;
          break;
        }
        if (RE_MSG_CTX_LINE.test(sub)) {
          i++;
          continue;
        }
        break;
      }
      continue;
    }
    if (trimmed === '[QueueReminder]') {
      stripped = true;
      i++;
      while (i < lines.length) {
        const sub = lines[i].trim();
        if (!sub) {
          i++;
          if (i < lines.length && lines[i].trim() === '') {
            break;
          }
          continue;
        }
        if (RE_QUEUE_ITEM.test(sub)) {
          i++;
          continue;
        }
        break;
      }
      continue;
    }
    if (RE_STEER_PREFIX.test(trimmed) && !wasSteer) {
      wasSteer = true;
      stripped = true;
      i++;
      continue;
    }
    const peerMatch = RE_PEER_HEADER.exec(trimmed);
    if (peerMatch) {
      isPeerReply = true;
      stripped = true;
      skipDeliveryHint = true;
      peerReplyTaskId = peerMatch[1] || '';
      const rest = trimmed.slice(peerMatch[0].length).trim();
      i++;
      let nextTrimmed = i < lines.length ? lines[i].trim() : '';
      const wrapMatch = RE_PEER_WRAPPER.exec(nextTrimmed);
      if (wrapMatch) {
        senderSpecialist = wrapMatch[1] || senderSpecialist;
        const intr = RE_PEER_INTERRUPT.exec(nextTrimmed);
        if (intr) {
          reportStatus = String(intr[1] || 'failed').trim();
          kept.push(`子任务执行中断（${reportStatus}），未产出最终结果。`);
        }
        i++;
        nextTrimmed = i < lines.length ? lines[i].trim() : '';
      }
      if (rest) {
        kept.push(rest);
      }
      continue;
    }
    const reportMatch = isPeerReply ? RE_REPORT_HEADER.exec(trimmed) : null;
    if (reportMatch) {
      stripped = true;
      senderSpecialist = reportMatch[1] || senderSpecialist;
      reportStatus = reportMatch[2] || reportStatus;
      i++;
      continue;
    }
    const receiptMatch = RE_RECEIPT.exec(trimmed);
    if (receiptMatch) {
      stripped = true;
      receiptMeta = parseReceiptMeta(receiptMatch[1]);
      i++;
      continue;
    }
    if (trimmed.startsWith('[user_intervention:')) {
      stripped = true;
      const block = [trimmed];
      i++;
      while (!block[block.length - 1].trim().endsWith(']') && i < lines.length) {
        block.push(lines[i]);
        i++;
      }
      interventions.push(block.join('\n'));
      continue;
    }
    if (
      skipDeliveryHint &&
      trimmed === '请验收后直接向牢大交付/汇总，或推进下一棒。'
    ) {
      stripped = true;
      i++;
      continue;
    }
    if (trimmed) {
      skipDeliveryHint = false;
    }
    kept.push(line);
    i++;
  }

  const cleanText = kept.join('\n').replace(/^\n+|\n+$/g, '').trim();
  return {
    cleanText,
    stripped,
    isPeerReply,
    wasSteer,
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
  const originCallId = String(input.originCallId || input.origin_call_id || '');
  const role = String(input.role || '').trim();
  const stripped = stripProtocolEnvelope(raw);
  const isReceipt =
    sender === 'peer_reply' ||
    originCallId.startsWith('peer_reply_') ||
    stripped.isPeerReply;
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
  const isAgentSender =
    sender === 'agent' ||
    sender === 'consult' ||
    sender === 'handoff' ||
    sender === 'wish';
  const isHuman =
    !input.isAgent &&
    !isAgentSender &&
    (sender === 'user' || role === 'user' || !sender);
  if (isHuman && !input.isSteer && !stripped.wasSteer) {
    return {
      lane: FEED_LANE.USER,
      cleanText: stripped.cleanText,
      isUserBubble: true,
      isReceiptCard: false,
      isSteer: false,
      senderSpecialist: '',
    };
  }
  if (isHuman && (input.isSteer || stripped.wasSteer)) {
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
    lane: FEED_LANE.PEER,
    cleanText: stripped.cleanText,
    isUserBubble: false,
    isReceiptCard: false,
    isSteer: false,
    senderSpecialist: senderSpecialist || String(input.sender_specialist || 'main'),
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
