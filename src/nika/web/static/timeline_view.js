/* Task & thread phase timeline bar (read-only view over /timeline APIs). */

const PHASE_META = [
  ['queued', '排队', 'var(--muted, #8b949e)'],
  ['model_ttft', '模型首字', '#d29922'],
  ['model_generating', '模型生成', '#2f81f7'],
  ['tool_exec', '工具执行', '#3fb950'],
  ['peer_wait', '分身等待', '#a371f7'],
  ['unobserved', '未观测', '#6e7681'],
];

function fmtMs(ms) {
  const n = Number(ms) || 0;
  return n >= 1000 ? (n / 1000).toFixed(2) + 's' : n.toFixed(1) + 'ms';
}

function buildBar(doc, phases, spanMs) {
  const bar = doc.createElement('div');
  bar.className = 'tl-bar';
  for (const [key, label, color] of PHASE_META) {
    const ms = Number(phases?.[key]?.wall_ms) || 0;
    if (ms > 0) {
      const seg = doc.createElement('div');
      seg.className = 'tl-seg';
      seg.dataset.phase = key;
      seg.style.width = ((ms / spanMs) * 100).toFixed(3) + '%';
      seg.style.background = color;
      seg.title = `${label}: ${fmtMs(ms)}`;
      bar.appendChild(seg);
    }
  }
  return bar;
}

function buildLegend(doc, phases) {
  const legend = doc.createElement('div');
  legend.className = 'tl-legend';
  for (const [key, label] of PHASE_META) {
    const item = doc.createElement('span');
    item.className = 'tl-legend-item';
    item.textContent = `${label} ${fmtMs(phases?.[key]?.wall_ms)}`;
    legend.appendChild(item);
  }
  return legend;
}

function buildNotes(doc, data) {
  const notes = doc.createElement('div');
  notes.className = 'tl-notes';
  const exp = data?.explanation || {};
  const lines = [
    `总墙钟 ${fmtMs(data?.span?.wall_ms)} · ${exp.termination || ''}`,
  ];
  for (const r of data?.retries || []) {
    lines.push(
      `步骤 ${r.step} 重试 #${r.from_attempt}→#${r.to_attempt}: ${r.error || ''}`
    );
  }
  for (const n of exp.notes || []) {
    lines.push(String(n));
  }
  notes.textContent = lines.join('\n');
  return notes;
}

export function renderTimelinePanel(doc, data, { onOpenThread } = {}) {
  const panel = doc.createElement('div');
  panel.className = 'tl-panel';
  const spanMs = Math.max(1, Number(data?.span?.wall_ms) || 1);
  panel.appendChild(buildBar(doc, data?.phases, spanMs));
  panel.appendChild(buildLegend(doc, data?.phases));
  panel.appendChild(buildNotes(doc, data));
  if (typeof onOpenThread === 'function') {
    const btn = doc.createElement('button');
    btn.type = 'button';
    btn.className = 'tl-thread-btn';
    btn.textContent = '查看会话时间线';
    btn.onclick = (e) => {
      e?.stopPropagation?.();
      void onOpenThread(panel);
    };
    panel.appendChild(btn);
  }
  return panel;
}
