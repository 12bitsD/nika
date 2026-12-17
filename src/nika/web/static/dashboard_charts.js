// Hand-crafted inline SVG charts for Nika Studio Dashboard (zero dependencies).

const TONES = new Set(['accent', 'accent-2', 'ok', 'warn', 'err']);
const DONUT_COLORS = [
  'var(--accent)',
  'var(--accent-2)',
  'var(--ok)',
  'var(--warn)',
  'var(--err)',
];

export function escHtml(raw) {
  return String(raw ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function num(v) {
  const n = Number(v);
  return Number.isFinite(n) && n > 0 ? n : 0;
}

function fmt(n) {
  return String(Math.round(n * 100) / 100);
}

export function formatCompactTokens(v) {
  let n = num(v);
  const unit = (div, digits, suffix, nextDiv) => {
    const rounded = Number((n / div).toFixed(digits));
    if (nextDiv && rounded * div >= nextDiv) {
      n = nextDiv;
      return null;
    }
    return String(rounded).replace(/\.0$/, '') + suffix;
  };
  if (n >= 1e9) {
    return unit(1e9, n >= 1e10 ? 0 : 1, 'B', 0);
  }
  if (n >= 1e6) {
    return unit(1e6, n >= 1e7 ? 0 : 1, 'M', 1e9) || unit(1e9, 1, 'B', 0);
  }
  if (n >= 1e3) {
    return unit(1e3, n >= 1e4 ? 0 : 1, 'k', 1e6) || unit(1e6, 1, 'M', 1e9);
  }
  return String(Math.round(n));
}

let _gradSeq = 0;

export function formatUsd(v) {
  const n = Number(v);
  const safe = Number.isFinite(n) && n > 0 ? n : 0;
  return '$' + (safe >= 100 ? safe.toFixed(2) : safe.toFixed(safe >= 1 ? 2 : 4));
}

function niceCeil(rawMax) {
  if (rawMax <= 0) {
    return 4;
  }
  const exp = Math.floor(Math.log10(rawMax));
  const base = Math.pow(10, exp);
  const frac = rawMax / base;
  const step = frac <= 1 ? 1 : frac <= 2 ? 2 : frac <= 2.5 ? 2.5 : frac <= 5 ? 5 : 10;
  return step * base;
}

function smoothPath(pts, minY = -Infinity, maxY = Infinity) {
  if (!pts.length) {
    return '';
  }
  if (pts.length === 1) {
    return `M ${fmt(pts[0][0])} ${fmt(pts[0][1])}`;
  }
  const clampY = (v) => Math.min(maxY, Math.max(minY, v));
  let d = `M ${fmt(pts[0][0])} ${fmt(pts[0][1])}`;
  for (let i = 0; i < pts.length - 1; i++) {
    const p0 = pts[Math.max(0, i - 1)];
    const p1 = pts[i];
    const p2 = pts[i + 1];
    const p3 = pts[Math.min(pts.length - 1, i + 2)];
    const c1x = p1[0] + (p2[0] - p0[0]) / 6;
    const c1y = clampY(p1[1] + (p2[1] - p0[1]) / 6);
    const c2x = p2[0] - (p3[0] - p1[0]) / 6;
    const c2y = clampY(p2[1] - (p3[1] - p1[1]) / 6);
    d += ` C ${fmt(c1x)} ${fmt(c1y)}, ${fmt(c2x)} ${fmt(c2y)}, ${fmt(p2[0])} ${fmt(p2[1])}`;
  }
  return d;
}

export function renderUsageTrendChart(daysData) {
  const gradId = `dashTrendGrad${++_gradSeq}`;
  const rows = Array.isArray(daysData) ? daysData : [];
  const W = 720;
  const H = 250;
  const pad = { top: 16, right: 14, bottom: 30, left: 48 };
  const pw = W - pad.left - pad.right;
  const ph = H - pad.top - pad.bottom;
  const baseY = pad.top + ph;
  const totals = rows.map((r) => num(r?.input_tokens) + num(r?.output_tokens));
  const cached = rows.map((r) => num(r?.cached_tokens));
  const maxVal = niceCeil(Math.max(0, ...totals, ...cached) * 1.08);
  const n = rows.length;
  const xAt = (i) => (n <= 1 ? pad.left + pw / 2 : pad.left + (i / (n - 1)) * pw);
  const yAt = (v) => baseY - (Math.min(maxVal, Math.max(0, v)) / maxVal) * ph;

  const grid = [];
  for (let t = 0; t <= 4; t++) {
    const val = (maxVal / 4) * t;
    const y = yAt(val);
    grid.push(
      `<line x1="${pad.left}" y1="${fmt(y)}" x2="${W - pad.right}" y2="${fmt(y)}" ` +
        'stroke="var(--line)" stroke-width="1" stroke-dasharray="3 4"/>',
      `<text x="${pad.left - 8}" y="${fmt(y + 3.5)}" text-anchor="end" ` +
        'fill="var(--muted)" font-size="10.5" style="font-variant-numeric:tabular-nums">' +
        `${formatCompactTokens(val)}</text>`,
    );
  }

  const bars = [];
  const barW = n > 1 ? Math.max(2, Math.min(18, (pw / n) * 0.42)) : 18;
  rows.forEach((_, i) => {
    const h = (cached[i] / maxVal) * ph;
    if (h > 0.4) {
      const x = xAt(i) - barW / 2;
      bars.push(
        `<rect x="${fmt(x)}" y="${fmt(baseY - h)}" width="${fmt(barW)}" height="${fmt(h)}" ` +
          'rx="2" fill="var(--accent-2)" opacity="0.45"/>',
      );
    }
  });

  const pts = totals.map((v, i) => [xAt(i), yAt(v)]);
  const lineD = smoothPath(pts, pad.top, baseY);
  let area = '';
  let line = '';
  if (n > 1) {
    const areaD =
      `${lineD} L ${fmt(pts[n - 1][0])} ${fmt(baseY)} L ${fmt(pts[0][0])} ${fmt(baseY)} Z`;
    area = `<path d="${areaD}" fill="url(#${gradId})"/>`;
    line =
      `<path d="${lineD}" fill="none" stroke="var(--accent)" stroke-width="2" ` +
      'stroke-linecap="round" stroke-linejoin="round"/>';
  } else if (n === 1) {
    line = `<circle cx="${fmt(pts[0][0])}" cy="${fmt(pts[0][1])}" r="4" fill="var(--accent)"/>`;
  }

  const labels = [];
  const tickCount = Math.min(n, 7);
  if (n === 1) {
    const d = String(rows[0]?.day || '').slice(5).replace('-', '/');
    labels.push(
      `<text x="${fmt(xAt(0))}" y="${H - 8}" text-anchor="middle" fill="var(--muted)" font-size="10.5">${escHtml(d)}</text>`,
    );
  } else if (tickCount > 1) {
    for (let k = 0; k < tickCount; k++) {
      const idx = Math.round((k / (tickCount - 1)) * (n - 1));
      const d = String(rows[idx]?.day || '').slice(5).replace('-', '/');
      const anchor = k === 0 ? 'start' : k === tickCount - 1 ? 'end' : 'middle';
      labels.push(
        `<text x="${fmt(xAt(idx))}" y="${H - 8}" text-anchor="${anchor}" fill="var(--muted)" font-size="10.5">${escHtml(d)}</text>`,
      );
    }
  }

  const hits = rows.map((r, i) => {
    const cx = xAt(i);
    const w = n > 1 ? pw / (n - 1) : pw;
    const hx = n > 1 ? Math.max(pad.left, cx - w / 2) : pad.left;
    const hw = n > 1 ? Math.min(w, W - pad.right - hx) : pw;
    return (
      `<rect class="dash-hit" data-focus-key="chart-hit:${escHtml(r?.day || String(i))}" data-idx="${i}" data-day="${escHtml(r?.day || '')}" ` +
      `data-in="${num(r?.input_tokens)}" data-out="${num(r?.output_tokens)}" ` +
      `data-cached="${num(r?.cached_tokens)}" data-cost="${num(r?.est_cost_usd)}" ` +
      `data-x="${fmt(cx)}" data-y="${fmt(pts[i][1])}" ` +
      `x="${fmt(hx)}" y="${pad.top}" width="${fmt(hw)}" height="${ph}" ` +
      'fill="transparent" tabindex="0" role="img" aria-label="' +
      `${escHtml(r?.day || '')}: ${formatCompactTokens(totals[i])} tokens"/>`
    );
  });

  const empty =
    n === 0
      ? `<text x="${W / 2}" y="${H / 2}" text-anchor="middle" fill="var(--muted)" font-size="12">暂无用量数据</text>`
      : '';

  return (
    `<svg class="dash-trend-svg" viewBox="0 0 ${W} ${H}" width="100%" height="${H}" ` +
    'role="img" aria-label="每日 Token 用量趋势">' +
    `<defs><linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">` +
    '<stop offset="0%" stop-color="var(--accent)" stop-opacity="0.28"/>' +
    '<stop offset="100%" stop-color="var(--accent)" stop-opacity="0"/>' +
    '</linearGradient></defs>' +
    grid.join('') +
    bars.join('') +
    area +
    line +
    labels.join('') +
    '<g class="dash-crosshair" visibility="hidden" pointer-events="none">' +
    `<line class="dash-crosshair-line" x1="0" y1="${pad.top}" x2="0" y2="${baseY}" stroke="var(--line-strong)" stroke-width="1"/>` +
    '<circle class="dash-crosshair-dot" cx="0" cy="0" r="4" fill="var(--accent)" stroke="var(--surface)" stroke-width="2"/>' +
    '</g>' +
    hits.join('') +
    empty +
    '</svg>'
  );
}

function polar(cx, cy, r, deg) {
  const rad = ((deg - 90) * Math.PI) / 180;
  return [cx + r * Math.cos(rad), cy + r * Math.sin(rad)];
}

function donutArc(cx, cy, rOuter, rInner, startDeg, endDeg) {
  const span = Math.max(0, endDeg - startDeg);
  const large = span > 180 ? 1 : 0;
  const [x0, y0] = polar(cx, cy, rOuter, startDeg);
  const [x1, y1] = polar(cx, cy, rOuter, endDeg);
  const [x2, y2] = polar(cx, cy, rInner, endDeg);
  const [x3, y3] = polar(cx, cy, rInner, startDeg);
  return (
    `M ${fmt(x0)} ${fmt(y0)} A ${rOuter} ${rOuter} 0 ${large} 1 ${fmt(x1)} ${fmt(y1)} ` +
    `L ${fmt(x2)} ${fmt(y2)} A ${rInner} ${rInner} 0 ${large} 0 ${fmt(x3)} ${fmt(y3)} Z`
  );
}

export function renderSpecialistDonut(specialists) {
  const all = Array.isArray(specialists) ? specialists : [];
  const list = all.slice(0, 5);
  if (all.length > 5) {
    const rest = all.slice(5).reduce(
      (acc, s) => ({
        input_tokens: acc.input_tokens + num(s?.input_tokens),
        output_tokens: acc.output_tokens + num(s?.output_tokens),
      }),
      { input_tokens: 0, output_tokens: 0 },
    );
    list.push({ specialist: '其他', ...rest });
  }
  const values = list.map((s) => num(s?.input_tokens) + num(s?.output_tokens));
  const total = values.reduce((a, b) => a + b, 0);
  const cx = 100;
  const cy = 100;
  const rOuter = 84;
  const rInner = 58;
  let arcs = '';
  if (total > 0) {
    let angle = 0;
    values.forEach((v, i) => {
      if (v <= 0) {
        return;
      }
      const sweep = (v / total) * 360;
      const gap = values.filter((x) => x > 0).length > 1 ? Math.min(2.4, sweep * 0.2) : 0;
      if (sweep >= 359.9) {
        arcs +=
          `<circle cx="${cx}" cy="${cy}" r="${(rOuter + rInner) / 2}" fill="none" ` +
          `stroke="${DONUT_COLORS[i % 5]}" stroke-width="${rOuter - rInner}"/>`;
        return;
      }
      const d = donutArc(cx, cy, rOuter, rInner, angle + gap / 2, angle + sweep - gap / 2);
      arcs += `<path d="${d}" fill="${DONUT_COLORS[i % 5]}" data-spec="${escHtml(list[i]?.specialist || '')}"/>`;
      angle += sweep;
    });
  } else {
    arcs = `<circle cx="${cx}" cy="${cy}" r="${(rOuter + rInner) / 2}" fill="none" stroke="var(--surface-3)" stroke-width="${rOuter - rInner}"/>`;
  }
  return (
    '<svg class="dash-donut-svg" viewBox="0 0 200 200" width="200" height="200" role="img" aria-label="分身 Token 占比">' +
    arcs +
    `<text x="${cx}" y="${cy - 2}" text-anchor="middle" fill="var(--fg)" font-size="22" font-weight="600" style="font-variant-numeric:tabular-nums">${formatCompactTokens(total)}</text>` +
    `<text x="${cx}" y="${cy + 18}" text-anchor="middle" fill="var(--muted)" font-size="11">总 Tokens</text>` +
    '</svg>'
  );
}

export function renderSparkline(points, tone = 'accent') {
  const color = TONES.has(tone) ? `var(--${tone})` : 'var(--accent)';
  const vals = (Array.isArray(points) ? points : []).map(num);
  const W = 96;
  const H = 28;
  const padY = 4;
  const n = vals.length;
  const maxV = Math.max(1, ...vals);
  const pts = vals.map((v, i) => [
    n <= 1 ? W / 2 : (i / (n - 1)) * (W - 4) + 2,
    H - padY - (v / maxV) * (H - padY * 2),
  ]);
  let body = `<line x1="2" y1="${H - padY}" x2="${W - 2}" y2="${H - padY}" stroke="var(--line)" stroke-width="1"/>`;
  if (n > 1) {
    const d = smoothPath(pts, padY, H - padY);
    body =
      `<path d="${d} L ${fmt(pts[n - 1][0])} ${H - padY} L ${fmt(pts[0][0])} ${H - padY} Z" fill="${color}" opacity="0.12"/>` +
      `<path d="${d}" fill="none" stroke="${color}" stroke-width="1.6" stroke-linecap="round"/>`;
  } else if (n === 1) {
    body += `<circle cx="${fmt(pts[0][0])}" cy="${fmt(pts[0][1])}" r="2.5" fill="${color}"/>`;
  }
  return `<svg class="dash-spark" viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" aria-hidden="true">${body}</svg>`;
}

export function renderCompletionRing(done, total) {
  const d = num(done);
  const t = Math.max(d, num(total));
  const pct = t > 0 ? Math.min(1, d / t) : 0;
  const r = 15;
  const c = 2 * Math.PI * r;
  const offset = c * (1 - pct);
  return (
    '<svg class="dash-ring" viewBox="0 0 40 40" width="40" height="40" role="img" ' +
    `aria-label="任务完成率 ${Math.round(pct * 100)}%">` +
    `<circle cx="20" cy="20" r="${r}" fill="none" stroke="var(--surface-3)" stroke-width="4"/>` +
    `<circle cx="20" cy="20" r="${r}" fill="none" stroke="var(--ok)" stroke-width="4" ` +
    `stroke-linecap="round" stroke-dasharray="${fmt(c)}" stroke-dashoffset="${fmt(offset)}" transform="rotate(-90 20 20)"/>` +
    `<text x="20" y="23.5" text-anchor="middle" fill="var(--fg-dim)" font-size="9.5" font-weight="600">${Math.round(pct * 100)}%</text>` +
    '</svg>'
  );
}

const STACK_COLORS = [
  'var(--accent)',
  'var(--accent-2)',
  'var(--ok)',
  '#8b5cf6',
  '#06b6d4',
  'var(--warn)',
  '#ec4899',
  '#14b8a6',
  'var(--err)',
  '#64748b',
];

export const USAGE_METRICS = [
  { id: 'cost', label: '花费', unit: 'USD' },
  { id: 'tokens', label: 'Tokens', unit: 'tok' },
  { id: 'calls', label: '调用', unit: '次' },
  { id: 'latency', label: '延迟 P50', unit: 'ms' },
  { id: 'errors', label: '错误率', unit: '%' },
];

function usageMetricValue(bucket, metric = 'cost') {
  if (!bucket) {
    return 0;
  }
  if (metric === 'tokens') {
    return (
      num(bucket.total_tokens) ||
      num(bucket.input_tokens) + num(bucket.output_tokens)
    );
  }
  if (metric === 'calls') {
    return num(bucket.total_calls) || num(bucket.calls) + num(bucket.error_calls);
  }
  if (metric === 'latency') {
    return num(bucket.latency_p50);
  }
  if (metric === 'errors') {
    const rate = bucket.error_rate !== undefined
      ? num(bucket.error_rate)
      : num(bucket.error_calls) /
        Math.max(1, num(bucket.calls) + num(bucket.error_calls));
    return rate * 100;
  }
  return num(bucket.est_cost_usd);
}

export function formatMetricValue(value, metric = 'cost') {
  const v = num(value);
  if (metric === 'tokens') {
    return formatCompactTokens(v);
  }
  if (metric === 'latency') {
    return v >= 1000 ? `${(v / 1000).toFixed(1)}s` : `${Math.round(v)}ms`;
  }
  if (metric === 'errors') {
    return `${(Math.round(v * 10) / 10).toFixed(1)}%`;
  }
  if (metric === 'calls') {
    return String(Math.round(v));
  }
  return formatUsd(v);
}

export function stackedBreakdown(dayRow, metric = 'cost', stackBy = 'model') {
  const map = stackBy === 'specialist'
    ? (dayRow?.by_specialist || {})
    : (dayRow?.by_model || {});
  const entries = Object.entries(map)
    .map(([key, bucket]) => ({
      key,
      value: usageMetricValue(bucket, metric),
      bucket,
    }))
    .sort((a, b) => b.value - a.value);
  if (entries.length) {
    return entries;
  }
  const v = usageMetricValue(dayRow, metric);
  return v > 0 ? [{ key: '历史未关联明细', value: v, bucket: dayRow }] : [];
}

export function renderStackedUsageChart(
  daysData,
  { metric = 'cost', stackBy = 'model', selectedDay = '' } = {},
) {
  const rows = Array.isArray(daysData) ? daysData : [];
  const W = 760;
  const H = 260;
  const pad = { top: 16, right: 14, bottom: 30, left: 52 };
  const pw = W - pad.left - pad.right;
  const ph = H - pad.top - pad.bottom;
  const baseY = pad.top + ph;
  const additive = metric === 'cost' || metric === 'tokens' || metric === 'calls';

  const perDay = rows.map((r) => {
    const items = stackedBreakdown(r, metric, stackBy);
    const top = additive
      ? items.reduce((s, x) => s + x.value, 0)
      : Math.max(0, ...items.map((x) => x.value));
    return { day: String(r?.day || ''), items, top };
  });
  const maxVal = niceCeil(Math.max(0, ...perDay.map((d) => d.top)) * 1.08);
  const allKeys = [];
  for (const d of perDay) {
    for (const item of d.items) {
      if (!allKeys.includes(item.key)) {
        allKeys.push(item.key);
      }
    }
  }
  const colorOf = (key) =>
    STACK_COLORS[Math.max(0, allKeys.indexOf(key)) % STACK_COLORS.length];

  const grid = [];
  for (let t = 0; t <= 4; t++) {
    const val = (maxVal / 4) * t;
    const y = baseY - (val / maxVal) * ph;
    grid.push(
      `<line x1="${pad.left}" y1="${fmt(y)}" x2="${W - pad.right}" y2="${fmt(y)}" ` +
        'stroke="var(--line)" stroke-width="1" stroke-dasharray="3 4"/>',
      `<text x="${pad.left - 8}" y="${fmt(y + 3.5)}" text-anchor="end" ` +
        'fill="var(--muted)" font-size="10.5" style="font-variant-numeric:tabular-nums">' +
        `${escHtml(formatMetricValue(val, metric))}</text>`,
    );
  }

  const n = rows.length;
  const slot = n > 0 ? pw / n : pw;
  const barW = Math.max(6, Math.min(34, slot * 0.62));
  const bars = [];
  const labels = [];
  const hits = [];
  perDay.forEach((d, i) => {
    const cx = pad.left + slot * i + slot / 2;
    const isSel = d.day && d.day === selectedDay;
    if (isSel) {
      bars.push(
        `<rect x="${fmt(pad.left + slot * i + 1)}" y="${pad.top - 4}" ` +
          `width="${fmt(Math.max(2, slot - 2))}" height="${ph + 8}" rx="4" ` +
          'fill="var(--accent-soft)" stroke="var(--accent)" stroke-width="1"/>',
      );
    }
    if (additive) {
      let acc = 0;
      for (const item of d.items) {
        const h = (item.value / maxVal) * ph;
        const y = baseY - ((acc + item.value) / maxVal) * ph;
        acc += item.value;
        if (h <= 0.15) {
          continue;
        }
        bars.push(
          `<rect class="dash-stack-seg" data-day="${escHtml(d.day)}" ` +
            `data-key="${escHtml(item.key)}" x="${fmt(cx - barW / 2)}" y="${fmt(y)}" ` +
            `width="${fmt(barW)}" height="${fmt(h)}" rx="1.5" fill="${colorOf(item.key)}"/>`,
        );
      }
    } else {
      const gw = Math.max(2, barW / Math.max(1, d.items.length));
      d.items.forEach((item, j) => {
        const h = (item.value / maxVal) * ph;
        if (h <= 0.15) {
          return;
        }
        bars.push(
          `<rect class="dash-stack-seg" data-day="${escHtml(d.day)}" ` +
            `data-key="${escHtml(item.key)}" x="${fmt(cx - barW / 2 + j * gw)}" ` +
            `y="${fmt(baseY - h)}" width="${fmt(Math.max(1, gw - 1))}" height="${fmt(h)}" ` +
            `rx="1.5" fill="${colorOf(item.key)}"/>`,
        );
      });
    }
    hits.push(
      `<rect class="dash-hit dash-stack-hit" data-idx="${i}" data-day="${escHtml(d.day)}" ` +
        `x="${fmt(pad.left + slot * i)}" y="${pad.top}" width="${fmt(slot)}" height="${ph}" ` +
        'fill="transparent" tabindex="0" role="button" aria-label="' +
        `${escHtml(d.day)} 查看当日任务明细"/>`,
    );
    const tickEvery = Math.max(1, Math.ceil(n / 8));
    if (i % tickEvery === 0 || i === n - 1 || isSel) {
      labels.push(
        `<text x="${fmt(cx)}" y="${H - 8}" text-anchor="middle" fill="var(--muted)" ` +
          `font-size="10.5">${escHtml(d.day.slice(5).replace('-', '/'))}</text>`,
      );
    }
  });

  return (
    `<svg class="dash-trend-svg dash-stack-svg" viewBox="0 0 ${W} ${H}" width="100%" ` +
    `height="${H}" role="img" aria-label="按日${stackBy === 'specialist' ? '分身' : '模型'}用量堆叠图">` +
    grid.join('') +
    bars.join('') +
    labels.join('') +
    hits.join('') +
    '</svg>'
  );
}

const WATCH_STATE_PATHS = {
  active:
    '<circle cx="8" cy="8" r="3" fill="currentColor"/>' +
    '<circle cx="8" cy="8" r="6" fill="none" stroke="currentColor" stroke-opacity="0.35" class="dash-pulse-ring"/>',
  sleeping:
    '<path d="M13 9.5A5.5 5.5 0 0 1 6.5 3a5.5 5.5 0 1 0 6.5 6.5Z" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/>',
  waiting_event:
    '<circle cx="8" cy="8" r="5.5" fill="none" stroke="currentColor" stroke-width="1.4"/>' +
    '<path d="M8 5v3l2 1.5" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>',
  need_decision:
    '<path d="M8 2 3 3.8v3.7c0 3.1 2.1 5.3 5 6.1 2.9-.8 5-3 5-6.1V3.8L8 2Z" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/>' +
    '<path d="M8 5.4v3m0 2.2h.01" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>',
  done:
    '<circle cx="8" cy="8" r="5.8" fill="none" stroke="currentColor" stroke-width="1.4"/>' +
    '<path d="m5.4 8.2 1.8 1.8 3.6-3.8" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>',
  paused:
    '<rect x="4.5" y="4" width="2.4" height="8" rx="0.8" fill="currentColor"/>' +
    '<rect x="9.1" y="4" width="2.4" height="8" rx="0.8" fill="currentColor"/>',
  failed:
    '<path d="M8 2.4 14.2 13H1.8L8 2.4Z" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/>' +
    '<path d="M8 6.4v3m0 1.8h.01" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>',
  planning:
    '<circle cx="8" cy="8" r="5.8" fill="none" stroke="currentColor" stroke-width="1.4"/>' +
    '<path d="m10.6 5.4-1.4 3.8-3.8 1.4 1.4-3.8 3.8-1.4Z" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linejoin="round"/>',
};

export function renderWatchStateIcon(state) {
  const key = Object.prototype.hasOwnProperty.call(WATCH_STATE_PATHS, state)
    ? state
    : 'waiting_event';
  return (
    `<svg class="dash-state-icon st-${key}" viewBox="0 0 16 16" width="16" height="16" aria-hidden="true">` +
    WATCH_STATE_PATHS[key] +
    '</svg>'
  );
}

export function renderSpecialistAvatar(specialist) {
  const glyphs = {
    main: '<path d="M12 3l1.8 4.7L18.5 9.5l-4.7 1.8L12 16l-1.8-4.7L5.5 9.5l4.7-1.8L12 3Z"/>',
    coder: '<path d="m8.5 7-3.5 5 3.5 5m7-10 3.5 5-3.5 5M13.5 5.5l-3 13"/>',
    top_talent: '<path d="M12 3.5 14.6 9l5.9.8-4.3 4.1 1.1 5.8L12 16.9l-5.3 2.8 1.1-5.8-4.3-4.1L9.4 9 12 3.5Z"/>',
    doc_research: '<circle cx="10.5" cy="10.5" r="5.5"/><path d="m15 15 4.5 4.5M8 10.5h5M10.5 8v5"/>',
    eval: '<path d="M4 19V9m8 10V5m8 14v-7"/>',
  };
  const body = glyphs[specialist] || glyphs.main;
  return (
    '<svg class="dash-avatar-svg" viewBox="0 0 24 24" width="18" height="18" fill="none" ' +
    'stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    body +
    '</svg>'
  );
}

export function renderCompactionDailyChart(dailyRows) {
  const rows = Array.isArray(dailyRows) ? dailyRows : [];
  const W = 720;
  const H = 220;
  const pad = { top: 16, right: 14, bottom: 30, left: 48 };
  const pw = W - pad.left - pad.right;
  const ph = H - pad.top - pad.bottom;
  const baseY = pad.top + ph;
  const n = rows.length;
  const inputs = rows.map((r) => num(r?.input_tokens));
  const outputs = rows.map((r) => num(r?.output_tokens));
  const maxVal = niceCeil(Math.max(4, ...inputs, ...outputs) * 1.08);
  const xAt = (i) => (n <= 1 ? pad.left + pw / 2 : pad.left + (i / (n - 1)) * pw);
  const yAt = (v) => baseY - (Math.min(maxVal, Math.max(0, v)) / maxVal) * ph;

  const grid = [];
  for (let t = 0; t <= 4; t++) {
    const y = yAt((maxVal / 4) * t);
    grid.push(
      `<line x1="${pad.left}" y1="${fmt(y)}" x2="${W - pad.right}" y2="${fmt(y)}" ` +
        'stroke="var(--line)" stroke-width="1" stroke-dasharray="3 4"/>',
      `<text x="${pad.left - 8}" y="${fmt(y + 3.5)}" text-anchor="end" ` +
        'fill="var(--muted)" font-size="10.5" style="font-variant-numeric:tabular-nums">' +
        `${formatCompactTokens((maxVal / 4) * t)}</text>`,
    );
  }

  const bars = [];
  const slotW = n > 0 ? pw / Math.max(n, 1) : pw;
  const inW = Math.max(2, Math.min(10, slotW * 0.32));
  rows.forEach((_, i) => {
    const cx = xAt(i);
    const hi = (inputs[i] / maxVal) * ph;
    const ho = (outputs[i] / maxVal) * ph;
    if (hi > 0.4) {
      bars.push(
        `<rect x="${fmt(cx - inW - 1)}" y="${fmt(baseY - hi)}" width="${fmt(inW)}" height="${fmt(hi)}" ` +
          'rx="1.5" fill="var(--accent)" opacity="0.85"/>',
      );
    }
    if (ho > 0.4) {
      bars.push(
        `<rect x="${fmt(cx + 1)}" y="${fmt(baseY - ho)}" width="${fmt(inW)}" height="${fmt(ho)}" ` +
          'rx="1.5" fill="var(--accent-2)" opacity="0.85"/>',
      );
    }
  });

  const labels = [];
  const tickCount = Math.min(n, 7);
  if (n === 1) {
    labels.push(
      `<text x="${fmt(xAt(0))}" y="${H - 8}" text-anchor="middle" fill="var(--muted)" font-size="10.5">${escHtml(String(rows[0]?.day || '').slice(5).replace('-', '/'))}</text>`,
    );
  } else if (tickCount > 1) {
    for (let k = 0; k < tickCount; k++) {
      const idx = Math.round((k / (tickCount - 1)) * (n - 1));
      const d = String(rows[idx]?.day || '').slice(5).replace('-', '/');
      const anchor = k === 0 ? 'start' : k === tickCount - 1 ? 'end' : 'middle';
      labels.push(
        `<text x="${fmt(xAt(idx))}" y="${H - 8}" text-anchor="${anchor}" fill="var(--muted)" font-size="10.5">${escHtml(d)}</text>`,
      );
    }
  }

  const hits = rows.map((r, i) => {
    const cx = xAt(i);
    const w = n > 1 ? pw / (n - 1) : pw;
    const hx = n > 1 ? Math.max(pad.left, cx - w / 2) : pad.left;
    const hw = n > 1 ? Math.min(w, W - pad.right - hx) : pw;
    const peakY = Math.min(yAt(inputs[i]), yAt(outputs[i]));
    return (
      `<rect class="dash-hit" data-idx="${i}" data-day="${escHtml(r?.day || '')}" ` +
      `data-in="${inputs[i]}" data-out="${outputs[i]}" ` +
      `data-cached="${num(r?.cached_input_tokens)}" data-cost="0" ` +
      `data-x="${fmt(cx)}" data-y="${fmt(peakY)}" ` +
      `x="${fmt(hx)}" y="${pad.top}" width="${fmt(hw)}" height="${ph}" ` +
      'fill="transparent" tabindex="0" role="img" aria-label="' +
      `${escHtml(r?.day || '')}: ${num(r?.count)} compactions"/>`
    );
  });

  const hasAny = inputs.some((v) => v > 0) || outputs.some((v) => v > 0);
  const empty = !hasAny
    ? `<text x="${W / 2}" y="${H / 2}" text-anchor="middle" fill="var(--muted)" font-size="12">该时间范围内暂无压缩消耗</text>`
    : '';

  return (
    `<svg class="dash-chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="压缩 Token 趋势">` +
    grid.join('') +
    bars.join('') +
    labels.join('') +
    hits.join('') +
    empty +
    '<g class="dash-crosshair" visibility="hidden">' +
    '<line class="dash-crosshair-line" x1="0" y1="16" x2="0" y2="190" stroke="var(--muted)" stroke-dasharray="3 3"/>' +
    '<circle class="dash-crosshair-dot" cx="0" cy="0" r="3.5" fill="var(--accent)"/>' +
    '</g></svg>'
  );
}

export function renderCommitGraph(count) {
  const n = Math.max(0, Math.min(15, Math.trunc(num(count))));
  if (!n) {
    return '';
  }
  const rowH = 44;
  const h = Math.max(16, (n - 1) * rowH + 12);
  const parts = [];
  for (let i = 0; i < n; i++) {
    const y = 6 + i * rowH;
    if (i < n - 1) {
      parts.push(`<line x1="6" y1="${y + 4}" x2="6" y2="${y + rowH - 4}" stroke="var(--line-strong)" stroke-width="1.5"/>`);
    }
    const fill = i === 0 ? 'var(--accent)' : 'var(--surface)';
    parts.push(`<circle cx="6" cy="${y}" r="3.5" fill="${fill}" stroke="var(--accent)" stroke-width="1.5"/>`);
  }
  return `<svg class="dash-commit-graph" viewBox="0 0 12 ${h}" width="12" height="${h}" aria-hidden="true">${parts.join('')}</svg>`;
}
