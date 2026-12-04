const HTML_ENTITIES = [
  [/&/g, '&amp;'],
  [/</g, '&lt;'],
  [/>/g, '&gt;'],
  [/"/g, '&quot;'],
  [/'/g, '&#39;'],
];

export function escapeHtml(value) {
  let out = String(value ?? '');
  for (const [pattern, replacement] of HTML_ENTITIES) {
    out = out.replace(pattern, replacement);
  }
  return out;
}

export function headingSlug(text) {
  return String(text || '')
    .trim()
    .toLowerCase()
    .replace(/[^\p{L}\p{N}\s-]/gu, '')
    .replace(/\s+/g, '-')
    .replace(/^-+|-+$/g, '');
}
