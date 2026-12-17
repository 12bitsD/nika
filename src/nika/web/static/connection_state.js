// Pure connection-status & URL-location FSM shared by app / nav and BFS proofs.
// Zero DOM / network dependencies.

function safeDecodeHash(raw) {
  const text = String(raw || '');
  if (!text.startsWith('#')) {
    return '';
  }
  try {
    return decodeURIComponent(text.slice(1)).trim();
  } catch {
    return text.slice(1).trim();
  }
}

export function resolveThreadLocation(
  { hash = '', search = '', lastThread = '', knownThreads = null } = {},
  opts = {},
) {
  const hashKey = safeDecodeHash(hash);
  let queryKey = '';
  if (!opts.ignoreQueryThread && search) {
    try {
      queryKey = String(new URLSearchParams(String(search)).get('thread') || '').trim();
    } catch {
      queryKey = '';
    }
  }
  const fallback = String(lastThread || '').trim() || 'web:default';
  const explicitKey = hashKey || queryKey;
  if (explicitKey) {
    const known =
      !opts.skipKnownThreadCheck && Array.isArray(knownThreads)
        ? knownThreads
        : null;
    if (known && !known.includes(explicitKey)) {
      return {
        requestedKey: explicitKey,
        openThread: fallback,
        notice: opts.silentMissingThread ? '' : '未找到指定会话，已回到最近会话',
        found: false,
        explicit: true,
      };
    }
    return {
      requestedKey: explicitKey,
      openThread: explicitKey,
      notice: '',
      found: true,
      explicit: true,
    };
  }
  return {
    requestedKey: '',
    openThread: fallback,
    notice: '',
    found: true,
    explicit: false,
  };
}

function normalizeConnStatus(raw) {
  const s = String(raw || '').trim().toLowerCase();
  if (s === 'live' || s === '已连接' || s === '就绪') return 'live';
  if (s.includes('失败') || s === 'offline' || s === '已断线') return 'offline';
  if (s.startsWith('retry') || s.includes('重连中')) return 'retry';
  return 'connecting';
}

export function formatHealthTooltip(data) {
  if (!data || typeof data !== 'object') {
    return '服务连接正常';
  }
  const parts = [];
  if (data.version) parts.push(`版本 ${data.version}`);
  if (data.workspace || data.ws) parts.push(`工作区：${data.workspace || data.ws}`);
  if (data.pid) parts.push(`进程 ${data.pid}`);
  parts.push('服务运行正常');
  return parts.join(' · ');
}

export function createConnectionState() {
  return {
    status: 'connecting',
    disconnectedAt: 0,
    durationBucket: 'short',
    openThread: 'web:default',
    lastThread: 'web:default',
    requestedKey: '',
    notice: '',
    mobilePage: 'chat',
    running: false,
    healthRaw: null,
  };
}

function isLongOffline(disconnectedAt, now) {
  const t0 = Number(disconnectedAt) || 0;
  const t1 = Number(now) || 0;
  return t0 > 0 && t1 >= t0 && t1 - t0 >= 2000;
}

export function stepConnection(state, event, opts = {}) {
  if (!event || typeof event !== 'object') {
    return state;
  }
  switch (event.type) {
    case 'sse': {
      const status = normalizeConnStatus(event.status);
      if (status === 'live') {
        return { ...state, status, disconnectedAt: 0, durationBucket: 'short' };
      }
      const wasLive = state.status === 'live';
      const disconnectedAt =
        wasLive || !state.disconnectedAt
          ? Number(event.now) || state.disconnectedAt || 0
          : state.disconnectedAt;
      const durationBucket = opts.instantOfflineBanner
        ? 'long'
        : isLongOffline(disconnectedAt, event.now)
          ? 'long'
          : state.durationBucket;
      return { ...state, status, disconnectedAt, durationBucket };
    }
    case 'tick':
    case 'tick_2s': {
      if (state.status === 'live' || state.durationBucket === 'long') {
        return state;
      }
      const long = event.now
        ? isLongOffline(state.disconnectedAt, event.now)
        : !state.disconnectedAt;
      return long ? { ...state, durationBucket: 'long' } : state;
    }
    case 'boot': {
      const lastThread = String(event.lastThread || state.lastThread || 'web:default');
      const loc = resolveThreadLocation(
        {
          hash: event.hash || '',
          search: event.search || '',
          lastThread,
          knownThreads: event.knownThreads || null,
        },
        opts,
      );
      return {
        ...state,
        lastThread,
        openThread: loc.openThread,
        requestedKey: loc.requestedKey,
        notice: loc.notice,
      };
    }
    case 'mobile_nav':
      return { ...state, mobilePage: String(event.page || 'chat') };
    case 'running':
      return { ...state, running: Boolean(event.value) };
    case 'health':
      return { ...state, healthRaw: event.data || null };
    default:
      return state;
  }
}

export const MAX_HISTORY_RETRIES = 5;
const RETRY_BASE_MS = 1500;
const MAX_HISTORY_RETRY_MS = 30000;
const MAX_SSE_RECONNECT_MS = 15000;

// Session transport lifecycle (history load vs SSE liveness) shared by
// ThreadSession and BFS proofs. Opening/loading a thread's history is NOT a
// server disconnect: only transport failures (or cold boot) leave `live`.
export function createTransportState() {
  return { phase: 'idle', historyFailures: 0, sseFailures: 0 };
}

export function stepTransport(state, event, opts = {}) {
  const none = { connState: null, retry: null, exhaustedInitial: false, firstExhausted: false };
  switch (event?.type) {
    case 'open':
      return {
        state: { phase: 'history', historyFailures: 0, sseFailures: 0 },
        effect: {
          ...none,
          connState: opts.legacyConnectingOnOpen ? 'connecting…' : null,
        },
      };
    case 'history_ok':
      return {
        state: {
          phase: state.phase === 'live' ? 'live' : 'connecting',
          historyFailures: 0,
          sseFailures: 0,
        },
        effect: none,
      };
    case 'retry_fire':
      return {
        state: { ...state, phase: event.hasSeq ? 'connecting' : 'history' },
        effect: none,
      };
    case 'history_error': {
      const historyFailures = Math.min(state.historyFailures + 1, MAX_HISTORY_RETRIES + 2);
      const exhaustedInitial = !event.hasSeq && historyFailures > MAX_HISTORY_RETRIES;
      const exp = Math.min(historyFailures - 1, 5);
      return {
        state: { ...state, phase: 'retry', historyFailures },
        effect: {
          connState: opts.muteErrors
            ? null
            : (exhaustedInitial ? 'offline' : 'retry…'),
          retry: opts.noRetry
            ? null
            : {
                kind: event.hasSeq ? 'sse' : 'history',
                delayMs: Math.min(MAX_HISTORY_RETRY_MS, RETRY_BASE_MS * 2 ** exp),
              },
          exhaustedInitial,
          firstExhausted: exhaustedInitial && historyFailures === MAX_HISTORY_RETRIES + 1,
        },
      };
    }
    case 'sse_open':
      return {
        state: { phase: 'live', historyFailures: 0, sseFailures: 0 },
        effect: { ...none, connState: 'live' },
      };
    case 'sse_error':
    case 'sse_timeout': {
      const sseFailures = Math.min(state.sseFailures + 1, 5);
      const exp = Math.min(sseFailures - 1, 4);
      return {
        state: { ...state, phase: 'retry', sseFailures },
        effect: {
          ...none,
          connState: opts.muteErrors ? null : 'retry…',
          retry: opts.noRetry
            ? null
            : {
                kind: 'sse',
                delayMs: Math.min(MAX_SSE_RECONNECT_MS, RETRY_BASE_MS * 2 ** exp),
              },
        },
      };
    }
    case 'missing':
      // HTTP 404/410 proves the server is reachable; only the thread is gone.
      return {
        state: { phase: 'idle', historyFailures: 0, sseFailures: 0 },
        effect: { ...none, connState: opts.legacyBlankOnMissing ? '' : 'live' },
      };
    case 'close':
      return {
        state: { phase: 'idle', historyFailures: 0, sseFailures: 0 },
        effect: none,
      };
    default:
      return { state, effect: none };
  }
}

export function describeConnectionUi(state, { viewportWidth = 1440, opts = {} } = {}) {
  const isMobile = Number(viewportWidth) <= 768;
  const longOffline = state.status !== 'live' && state.durationBucket === 'long';
  const bannerVisible = opts.noMobileBanner
    ? !isMobile && longOffline
    : longOffline;
  const bannerByStatus = {
    offline: '已断线，正在自动重连…',
    retry: '连接中断，正在重连…',
    connecting: '正在连接服务器…',
  };
  const connByStatus = {
    live: '已连接',
    offline: '已断线',
    retry: '重连中…',
    connecting: '连接中…',
  };
  return {
    bannerVisible,
    bannerText: bannerByStatus[state.status] || '连接中…',
    connStateText: connByStatus[state.status] || '连接中…',
    healthText: longOffline ? '重连中' : '就绪',
    healthTitle: longOffline
      ? '连接中断，正在自动重连'
      : formatHealthTooltip(state.healthRaw),
    runningSuffix: longOffline && state.running ? ' · 待同步' : '',
  };
}
