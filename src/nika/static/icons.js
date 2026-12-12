const PATHS = Object.freeze({
  plus: '<path d="M12 5v14M5 12h14"/>',
  bell:
    '<path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9"/>' +
    '<path d="M13.73 21a2 2 0 0 1-3.46 0"/>',
  search:
    '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
  sidebar:
    '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/>',
  menu: '<path d="M4 6h16M4 12h16M4 18h16"/>',
  outline:
    '<path d="M9 6h11M9 12h11M9 18h11"/>' +
    '<circle cx="4.5" cy="6" r="1"/><circle cx="4.5" cy="12" r="1"/>' +
    '<circle cx="4.5" cy="18" r="1"/>',
  back: '<path d="m15 18-6-6 6-6"/>',
  chevron: '<path d="m9 6 6 6-6 6"/>',
  fork:
    '<circle cx="6" cy="5" r="2"/><circle cx="18" cy="5" r="2"/>' +
    '<circle cx="6" cy="19" r="2"/>' +
    '<path d="M6 7v10M18 7v2a4 4 0 0 1-4 4H6"/>',
  archive:
    '<rect x="3" y="4" width="18" height="4" rx="1"/>' +
    '<path d="M5 8v11a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V8M10 12h4"/>',
  command:
    '<path d="M9 9V6a3 3 0 1 0-3 3h3Zm0 0v6m0-6h6m-6 6v3a3 3 0 1 1-3-3h3Zm6-6h3a3 3 0 1 0-3-3v3Zm0 0v6m0 0h3a3 3 0 1 1-3 3v-3Z"/>',
  send: '<path d="M12 19V5m-6 6 6-6 6 6"/>',
  stop: '<rect x="6" y="6" width="12" height="12" rx="2"/>',
  clip:
    '<path d="m21 11.5-8.5 8.5a5 5 0 0 1-7-7l8.5-8.5a3.5 3.5 0 0 1 5 5l-8.5 8.5a2 2 0 0 1-3-3L16 7"/>',
  copy:
    '<rect x="9" y="9" width="12" height="12" rx="2"/>' +
    '<path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
  check: '<path d="m5 12 4 4L19 6"/>',
  play:
    '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="m10 8 6 4-6 4V8Z"/>',
  sparkle: '<path d="M12 3l2.2 5.8L20 11l-5.8 2.2L12 19l-2.2-5.8L4 11l5.8-2.2L12 3Z"/>',
  shield:
    '<path d="M12 3 4 6v6c0 5 3.4 8.4 8 9 4.6-.6 8-4 8-9V6l-8-3Z"/><path d="M12 8v4m0 4h.01"/>',
  folder:
    '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7Z"/>',
  dashboard:
    '<rect x="3" y="3" width="7" height="9" rx="1.5"/>' +
    '<rect x="14" y="3" width="7" height="5" rx="1.5"/>' +
    '<rect x="14" y="12" width="7" height="9" rx="1.5"/>' +
    '<rect x="3" y="16" width="7" height="5" rx="1.5"/>',
  palette:
    '<circle cx="12" cy="12" r="9"/><circle cx="8.5" cy="10" r="1"/><circle cx="12" cy="7.5" r="1"/><circle cx="15.5" cy="10" r="1"/><path d="M12 21a2.5 2.5 0 0 0 0-5c-1 0-1.5 1-3 1"/>',
  logout: '<path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4m7 14 5-5-5-5m5 5H9"/>',
  bot:
    '<rect x="4" y="8" width="16" height="12" rx="3"/><path d="M12 4v4m-4 5h.01M16 13h.01M9 17h6"/>',
  close: '<path d="M6 6l12 12M18 6 6 18"/>',
  arrowDown: '<path d="M12 5v14m6-6-6 6-6-6"/>',
  moon: '<path d="M20.5 14.1A8.5 8.5 0 0 1 9.9 3.5a8.5 8.5 0 1 0 10.6 10.6Z"/>',
  sun:
    '<circle cx="12" cy="12" r="4"/>' +
    '<path d="M12 2v2m0 16v2M4.93 4.93l1.41 1.41m11.32 11.32 1.41 1.41M2 12h2m16 0h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41"/>',
});

export function icon(name, cls = 'icon') {
  const body = PATHS[name] || PATHS.bot;
  return (
    `<svg class="${cls}" viewBox="0 0 24 24" fill="none" ` +
    'stroke="currentColor" stroke-width="1.75" stroke-linecap="round" ' +
    `stroke-linejoin="round" aria-hidden="true">${body}</svg>`
  );
}

export function setIconText(el, name, text, doc = el.ownerDocument) {
  const label = doc.createElement('span');
  label.textContent = text;
  el.innerHTML = icon(name);
  el.appendChild(label);
  el.dataset.iconHydrated = '1';
}

export function hydrateIcons(root) {
  root.querySelectorAll('[data-icon]').forEach((el) => {
    if (el.dataset.iconHydrated === '1' || el.querySelector('svg')) {
      return;
    }
    el.innerHTML = icon(el.dataset.icon) + (el.innerHTML || '');
    el.dataset.iconHydrated = '1';
  });
}
